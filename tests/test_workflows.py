import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys

import yaml

from conftest import ROOT
from rc import render
from rc.reconcile import INDEX_STEP

IMAGE = "ghcr.io/randomcontainers/tool"
WORKFLOWS = ROOT / ".github" / "workflows"
HADOLINT = re.compile(r"hadolint/hadolint:v[0-9.]+@sha256:[a-f0-9]{64}")


def test_hadolint_is_pinned_once():
    # build.yml lints the calling repository, test.yml the rendered combos: same version for both.
    build = HADOLINT.findall((WORKFLOWS / "build.yml").read_text())
    test = HADOLINT.findall((WORKFLOWS / "test.yml").read_text())
    assert len(build) == 1 and len(test) == 1
    assert build == test


def test_documented_dockerfile_snippets_are_linted():
    doc = (ROOT / "docs" / "adding-a-package.md").read_text()
    snippets = [b.split("```")[0] for b in doc.split("```dockerfile\n")[1:]]
    assert len(snippets) == 2
    for distro in ("ubuntu", "alpine"):
        fixture = (ROOT / "tests" / "fixtures" / "docs" / f"Dockerfile.{distro}").read_text()
        assert all(snippet in fixture for snippet in snippets)
        assert not re.search(r"^SHELL", fixture, re.M)
    steps = yaml.safe_load((WORKFLOWS / "test.yml").read_text())["jobs"]["render"]["steps"]
    lint = next(step for step in steps if step.get("name") == "Lint the rendered and documented Dockerfiles")
    assert '"$PWD/tests/fixtures/docs/"' in lint["run"]
    # test_golden_base compares these files with what rc bake writes.
    assert '"$PWD/tests/golden/base/"' in lint["run"]


def test_dockerfile_frontend_is_pinned():
    # BuildKit pulls the frontend named on the syntax line and runs it in the job that pushes.
    assert re.fullmatch(r"docker/dockerfile:1\.[0-9]+\.[0-9]+@sha256:[a-f0-9]{64}", render.DOCKERFILE_SYNTAX)


def test_hadolint_runs_before_the_plan():
    steps = yaml.safe_load((WORKFLOWS / "build.yml").read_text())["jobs"]["plan"]["steps"]
    names = [step.get("name") for step in steps]
    assert names.index("Lint Dockerfiles") < names.index("Plan")
    lint = steps[names.index("Lint Dockerfiles")]
    assert lint["working-directory"] == "src"
    assert "--network none" in lint["run"] and ':/src:ro"' in lint["run"]


def test_plan_reaches_the_other_jobs_as_an_artifact():
    text = (WORKFLOWS / "build.yml").read_text()
    jobs = yaml.safe_load(text)["jobs"]
    assert "plan" not in jobs["plan"]["outputs"]
    read = set(re.findall(r"needs\.plan\.outputs\.([A-Za-z0-9_-]+)", text))
    assert read and read <= set(jobs["plan"]["outputs"])
    steps = jobs["plan"]["steps"]
    names = [step.get("name") for step in steps]
    upload = steps[names.index("Upload plan")]
    assert names.index("Plan") < names.index("Upload plan")
    assert upload["uses"].startswith("actions/upload-artifact@")
    assert upload["with"] == {
        "name": "plan",
        "path": "${{ runner.temp }}/plan.json",
        "if-no-files-found": "error",
        "retention-days": 1,
    }
    readers = [name for name, job in jobs.items() if "plan.json" in str(job.get("steps")) and name != "plan"]
    assert readers == ["build", "merge", "release"]
    for name in readers:
        steps = jobs[name]["steps"]
        download = [s for s in steps if s.get("name") == "Download plan"]
        assert len(download) == 1
        assert download[0]["uses"].startswith("actions/download-artifact@")
        assert download[0]["with"] == {"name": "plan", "path": "${{ runner.temp }}"}
        first = next(i for i, s in enumerate(steps) if "plan.json" in s.get("run", ""))
        assert steps.index(download[0]) < first
    # The merge job downloads digests by pattern, which must not pick up the plan.
    patterns = [s["with"]["pattern"] for s in jobs["merge"]["steps"] if "pattern" in s.get("with", {})]
    assert patterns
    assert not any(fnmatch.fnmatchcase("plan", re.sub(r"\$\{\{.*?\}\}", "*", p)) for p in patterns)
    uploads = [s["with"]["name"] for job in jobs.values() for s in job["steps"] if "upload-artifact" in s.get("uses", "")]
    assert uploads.count("plan") == 1 and all(n.startswith("digests-") for n in uploads if n != "plan")


def test_artifact_actions_share_one_pin():
    text = (WORKFLOWS / "build.yml").read_text()
    for action in ("upload-artifact", "download-artifact"):
        pins = set(re.findall(rf"actions/{action}@[a-f0-9]{{40}} # v[0-9.]+", text))
        assert len(pins) == 1, pins


def test_only_the_reconcile_job_uses_the_bot_environment():
    jobs = yaml.safe_load((WORKFLOWS / "reconcile.yml").read_text())["jobs"]
    assert {name: job.get("environment") for name, job in jobs.items()} == {
        "reconcile": {"name": "bot", "deployment": False},
        "publish-status": None,
    }


def test_only_the_setup_step_gets_administration():
    steps = yaml.safe_load((WORKFLOWS / "reconcile.yml").read_text())["jobs"]["reconcile"]["steps"]
    tokens = {s["id"]: s for s in steps if "create-github-app-token" in s.get("uses", "")}
    admin = [i for i, s in tokens.items() if "permission-administration" in s["with"]]
    assert admin == ["admin-token"]
    assert tokens["admin-token"]["if"] == "${{ steps.reconcile.outputs.setup == 'true' }}"
    assert [k for k in tokens["admin-token"]["with"] if k.startswith("permission-")] == ["permission-administration"]
    users = [s for s in steps if "steps.admin-token.outputs.token" in str(s.get("env", {}))]
    assert len(users) == 1 and users[0]["run"].startswith("rc setup-repos ")
    reconcile = next(s for s in steps if s.get("id") == "reconcile")
    assert "--setup-file" in reconcile["run"] and "RC_ADMIN_TOKEN" not in reconcile["env"]


def test_commit_token_covers_only_the_planned_commits():
    steps = yaml.safe_load((WORKFLOWS / "reconcile.yml").read_text())["jobs"]["reconcile"]["steps"]
    tokens = {s["id"]: s for s in steps if "create-github-app-token" in s.get("uses", "")}
    writers = [i for i, s in tokens.items() if "write" in (s["with"].get("permission-contents"), s["with"].get("permission-workflows"))]
    assert writers == ["write-token"]
    token = tokens["write-token"]
    assert token["if"] == "${{ steps.reconcile.outputs.commits == 'true' }}"
    assert token["with"]["repositories"] == "${{ steps.reconcile.outputs.commit-repos }}"
    users = [s for s in steps if "steps.write-token.outputs.token" in str(s.get("env", {}))]
    assert len(users) == 1 and users[0]["run"].startswith("rc apply-commits ")
    reconcile = next(s for s in steps if s.get("id") == "reconcile")
    assert "--commit-file" in reconcile["run"] and set(reconcile["env"]) == {"RC_GITHUB_TOKEN", "RC_CI_TOKEN"}


def test_licenses_workflow_keeps_the_token_from_the_script():
    text = (WORKFLOWS / "licenses.yml").read_text()
    doc = yaml.safe_load(text)
    jobs = doc["jobs"]
    assert doc["permissions"] == {} and list(jobs) == ["plan", "collect", "commit"]
    assert {name: job.get("environment") for name, job in jobs.items()} == {
        "plan": None,
        "collect": None,
        "commit": {"name": "bot", "deployment": False},
    }
    assert [job["permissions"] for job in jobs.values()] == [{"contents": "read"}, {}, {"contents": "read"}]
    # Only the job without secrets or permissions runs the package's script.
    runs = {name: "\n".join(s.get("run", "") for s in job["steps"]) for name, job in jobs.items()}
    assert [name for name, run in runs.items() if "python3 scripts/bundled-licenses.py" in run] == ["collect"]
    assert "secrets." not in json.dumps(jobs["collect"]) and "secrets." not in json.dumps(jobs["plan"])
    assert all(s["with"]["persist-credentials"] is False for j in jobs.values() for s in j["steps"] if "checkout@" in s.get("uses", ""))
    # The token exists only after the check, for the repository of the checked commit.
    steps = jobs["commit"]["steps"]
    names = [s["name"] for s in steps]
    assert names[-3:] == ["Compare with the current license files", "Create token for the commit", "Commit"]
    token = steps[-2]["with"]
    assert token["repositories"] == "${{ steps.check.outputs.commit-repos }}"
    assert {k: v for k, v in token.items() if k.startswith("permission-")} == {"permission-contents": "write"}
    assert steps[-3]["env"] == {"DIGEST": "${{ needs.plan.outputs.digest }}"}
    # Inputs reach a shell only through the environment, and the reconciler finds its runs by this name.
    assert "${{" not in "".join(runs.values())
    assert doc["run-name"] == "Licenses ${{ inputs.package }} ${{ inputs.want }}"


def merge_steps():
    return yaml.safe_load((WORKFLOWS / "build.yml").read_text())["jobs"]["merge"]["steps"]


def test_tags_move_after_signing():
    steps = merge_steps()
    names = [step.get("name") for step in steps]
    order = ["Decide tags", INDEX_STEP, "Attest", "Attest, second attempt", "Attest, third attempt", "Sign", "Move tags"]
    assert [names.index(n) for n in order] == sorted(names.index(n) for n in order)
    assert names[-1] == "Move tags"
    # Nothing before the last step may push to a tag, and a failed step stops the job unless a later attempt follows it.
    assert [n for n, s in zip(names, steps) if "tags.args" in s.get("run", "")] == ["Move tags"]
    assert [n for n, s in zip(names, steps) if s.get("continue-on-error")] == ["Attest", "Attest, second attempt"]
    skip = "steps.decide.outputs.skip == 'false'"
    assert [steps[names.index(n)]["if"] for n in (INDEX_STEP, "Attest", "Install cosign", "Sign", "Move tags")] == [skip] * 5


def test_attest_is_tried_again_after_a_wait():
    steps = merge_steps()
    attempts = [i for i, s in enumerate(steps) if s.get("uses", "").startswith("actions/attest@")]
    assert len(attempts) == 3
    assert len({json.dumps([steps[i]["uses"], steps[i]["with"]]) for i in attempts}) == 1
    pins = set(re.findall(r"actions/attest@\S+ # \S+", (WORKFLOWS / "build.yml").read_text()))
    assert len(pins) == 1, pins
    for before, i in zip(attempts, attempts[1:]):
        failed = f"steps.{steps[before]['id']}.outcome == 'failure'"
        assert i == before + 2 and steps[i]["if"] == steps[i - 1]["if"] == failed
        assert re.fullmatch(r"sleep \d+", steps[i - 1]["run"])


MERGE_TOOL = """#!{python}
import hashlib, json, os, sys
path = os.environ["FAKE_STATE"]
state = json.load(open(path))
name, args = os.path.basename(sys.argv[0]), sys.argv[1:]
state["calls"].append([name, *args])
code = 0
if name == "cosign":
    code = 1 if state["cosign-failures"] else 0
    state["cosign-failures"] = max(0, state["cosign-failures"] - 1)
elif args[:3] == ["buildx", "imagetools", "create"]:
    names = [args[i + 1] for i, a in enumerate(args) if a == "--tag"]
    if "--annotation" in args:
        index = json.dumps(args[args.index("--annotation"):], indent=2)
        digest = "sha256:" + hashlib.sha256(index.encode()).hexdigest()
    else:
        digest = args[-1].partition("@")[2]
    if "--dry-run" in args:
        print(index)
    for ref in names:
        state["registry"][ref] = digest
    if "--metadata-file" in args:
        descriptor = {{"digest": state["pushed"] or digest}}
        json.dump({{"containerimage.descriptor": descriptor}}, open(args[args.index("--metadata-file") + 1], "w"))
elif args[:3] == ["buildx", "imagetools", "inspect"]:
    reads = state["reads"].get(args[3], [])
    digest = reads.pop(0) if reads else state["registry"].get(args[3])
    if digest:
        print(json.dumps({{"digest": digest}}))
    else:
        code = 1
json.dump(state, open(path, "w"))
sys.exit(code)
"""
# The workflow runs with bash 5; macOS has 3.2, without mapfile.
MAPFILE = """type mapfile >/dev/null 2>&1 || mapfile() {
  local value
  while IFS= read -r -d '' value; do eval "$4+=(\\"\\$value\\")"; done
}
"""
INDEX_ARGS = ["--annotation", "index:org.opencontainers.image.title=A 'title' with $(id)", f"{IMAGE}@sha256:{'1' * 64}", f"{IMAGE}@sha256:{'2' * 64}"]


def merge_step(tmp_path, name, *, cosign_failures=0, reads=None, pushed="", **env):
    """Run one step of the merge job with fake docker, cosign and sleep.

    `reads` holds the digests the registry returns for a tag before the true
    one, None for a failed read. Returns the exit code, the output, the state
    of the fakes and what the step wrote for GitHub.
    """
    script = next(s for s in merge_steps() if s.get("name") == name)["run"]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    for tool in ("docker", "cosign", "sleep"):
        (bin_dir / tool).write_text(MERGE_TOOL.format(python=sys.executable))
        (bin_dir / tool).chmod(0o755)
    args_dir = tmp_path / "imagetools"
    args_dir.mkdir()
    (args_dir / "index.args").write_text("".join(f"{a}\0" for a in INDEX_ARGS))
    (args_dir / "tags.args").write_text("".join(f"--tag\0{IMAGE}:{t}\0" for t in ("latest", "1.0-ubuntu26.04")))
    state, output, summary = (tmp_path / n for n in ("state.json", "output", "summary"))
    state.write_text(json.dumps({"registry": {}, "reads": reads or {}, "calls": [], "cosign-failures": cosign_failures, "pushed": pushed}))
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_STATE": str(state),
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(summary),
        "IMAGE": IMAGE,
        "REF": f"{IMAGE}:1.0-ubuntu26.04",
        **env,
    }
    command = ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", MAPFILE + script]
    result = subprocess.run(command, env=env, capture_output=True, text=True)
    written = "".join(p.read_text() for p in (output, summary) if p.exists())
    return result.returncode, result.stdout, json.loads(state.read_text()), written


def test_index_is_pushed_without_a_tag(tmp_path):
    code, _, state, output = merge_step(tmp_path / "ok", INDEX_STEP)
    index = json.dumps(INDEX_ARGS, indent=2)
    digest = "sha256:" + hashlib.sha256(index.encode()).hexdigest()
    assert code == 0
    assert state["registry"] == {f"{IMAGE}@{digest}": digest}
    assert output == f"digest={digest}\n"
    # The digest comes from the create command. Reading a tag back can return the previous image.
    metadata = str(tmp_path / "ok" / "imagetools" / "index.json")
    assert [c[3:] for c in state["calls"]] == [
        ["create", "--dry-run", *INDEX_ARGS],
        ["create", "--metadata-file", metadata, "--tag", f"{IMAGE}@{digest}", *INDEX_ARGS],
    ]

    code, out, _, output = merge_step(tmp_path / "other", INDEX_STEP, pushed=f"sha256:{'9' * 64}")
    assert code == 1 and output == "" and "::error::expected index " in out


def test_sign_waits_longer_after_each_failure(tmp_path):
    digest = f"sha256:{'3' * 64}"
    for failures, waits in ((0, []), (1, ["30"]), (4, ["30", "60", "120", "240"])):
        code, out, state, _ = merge_step(tmp_path / str(failures), "Sign", cosign_failures=failures, DIGEST=digest)
        assert code == 0 and "::error::" not in out
        assert [c[1] for c in state["calls"] if c[0] == "sleep"] == waits
        signs = [c for c in state["calls"] if c[0] == "cosign"]
        assert len(signs) == failures + 1 and all(c[-1] == f"{IMAGE}@{digest}" for c in signs)
    code, out, state, _ = merge_step(tmp_path / "all", "Sign", cosign_failures=99, DIGEST=digest)
    assert code == 1 and "::error::cosign sign failed 5 times" in out
    assert len([c for c in state["calls"] if c[0] == "cosign"]) == 5
    assert state["calls"][-1][0] == "cosign"


def test_move_tags_copies_the_signed_index(tmp_path):
    digest = f"sha256:{'3' * 64}"
    code, _, state, summary = merge_step(tmp_path / "ok", "Move tags", DIGEST=digest)
    assert code == 0
    assert state["registry"] == {f"{IMAGE}:latest": digest, f"{IMAGE}:1.0-ubuntu26.04": digest}
    assert state["calls"][0][4:] == ["--tag", f"{IMAGE}:latest", "--tag", f"{IMAGE}:1.0-ubuntu26.04", f"{IMAGE}@{digest}"]
    assert summary == f"- `{IMAGE}:1.0-ubuntu26.04@{digest}`\n"



def test_move_tags_waits_for_a_registry_that_lags(tmp_path):
    digest, old = f"sha256:{'3' * 64}", f"sha256:{'9' * 64}"
    latest, version = f"{IMAGE}:latest", f"{IMAGE}:1.0-ubuntu26.04"
    code, out, state, summary = merge_step(tmp_path / "late", "Move tags", DIGEST=digest, reads={latest: [old, old], version: [None]})
    assert code == 0 and "::error::" not in out and summary == f"- `{version}@{digest}`\n"
    assert [c[1] for c in state["calls"] if c[0] == "sleep"] == ["5", "10"]
    # The tags are pushed once.
    assert [c[3] for c in state["calls"] if c[0] == "docker"].count("create") == 1

    code, out, state, summary = merge_step(tmp_path / "never", "Move tags", DIGEST=digest, reads={latest: [old] * 99})
    assert code == 1 and summary == ""
    assert out.splitlines()[-1] == f"::error::not at the signed index {digest}: {latest} ({old})"
    assert [c[1] for c in state["calls"] if c[0] == "sleep"] == ["5", "10", "20", "40", "60", "120"]


FAKE_GH = """#!{python}
import json, os, sys
path = os.environ["FAKE_GH_STATE"]
state = json.load(open(path))
args = sys.argv[1:]
state["calls"].append(" ".join(args[:2]))
tag = args[2]
if args[:2] == ["release", "view"]:
    if tag not in state["releases"]:
        sys.exit(1)
    if "--json" in args:
        print("\\n".join(state["releases"][tag]))
elif args[:2] == ["release", "create"]:
    state["releases"][tag] = []
elif args[:2] == ["release", "upload"]:
    state["releases"][tag].append(os.path.basename(args[3]))
json.dump(state, open(path, "w"))
"""


def publish_release(tmp_path, releases):
    """Run the "Publish release" step of the release job against a fake gh."""
    steps = yaml.safe_load((WORKFLOWS / "build.yml").read_text())["jobs"]["release"]["steps"]
    script = next(s for s in steps if s.get("name") == "Publish release")["run"]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "gh").write_text(FAKE_GH.format(python=sys.executable))
    (bin_dir / "gh").chmod(0o755)
    assets = tmp_path / "source" / "assets"
    assets.mkdir(parents=True)
    for name in ("tool-1.0.tar.gz", "gts-0.7.6.tar.gz"):
        (assets / name).write_bytes(b"x")
    state = tmp_path / "state.json"
    state.write_text(json.dumps({"releases": releases, "calls": []}))
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "FAKE_GH_STATE": str(state),
        "RUNNER_TEMP": str(tmp_path),
        "REPO": "randomcontainers/tool",
        "SHA": "a" * 40,
        "TAG": "v1.0",
        "TITLE": "Tool 1.0 source",
        "NOTES": str(tmp_path / "NOTES.md"),
    }
    subprocess.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script], env=env, check=True, capture_output=True)
    return json.loads(state.read_text())


def test_source_release_uploads_only_missing_files(tmp_path):
    new = publish_release(tmp_path / "new", {})
    assert new["releases"]["v1.0"] == ["gts-0.7.6.tar.gz", "tool-1.0.tar.gz"]
    assert "release edit" not in new["calls"]
    same = publish_release(tmp_path / "same", {"v1.0": ["gts-0.7.6.tar.gz", "tool-1.0.tar.gz"]})
    assert "release upload" not in same["calls"] and "release edit" not in same["calls"]
    added = publish_release(tmp_path / "added", {"v1.0": ["tool-1.0.tar.gz"]})
    assert added["releases"]["v1.0"] == ["tool-1.0.tar.gz", "gts-0.7.6.tar.gz"]
    assert added["calls"].count("release upload") == 1 and added["calls"][-1] == "release edit"
