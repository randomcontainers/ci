import hashlib
import io
import json
import re
import zipfile
from datetime import timedelta

import pytest

from fakegithub import NOW, _json
from rc import cli, commits, licenses, locks
from rc.errors import RcError
from rc.github import GitHub
from world import LOCKS, ORG, World, lock_bytes

OLD, NEW = "2026.1.1", "2026.2.1"
REPO = f"{ORG}/streamlink"
SOURCES = """certifi {version} links static builds of the libraries below, listed as in
its source release. certifi is under MPL-2.0.

certifi {version}
  https://files.pythonhosted.org/packages/{path}/certifi-{version}.tar.gz
  sha256:{digest}
libxml2 {lib}
  https://download.gnome.org/sources/libxml2/{lib}/libxml2-{lib}.tar.xz
  sha256:{digest}
"""


def sources(version, lib="2.14.6", extra=""):
    digest = hashlib.sha256(version.encode()).hexdigest()
    path = f"{digest[:2]}/{digest[2:4]}/{digest[4:]}"
    return (SOURCES.format(version=version, lib=lib, digest=digest, path=path) + extra).encode()


def tree(version, **kw):
    base = f"licenses/certifi-{version}/bundled"
    return {f"{base}/SOURCES": sources(version, **kw), f"{base}/libxml2/Copyright": b"MIT\n", "licenses/GPL-3": b"GPL\n"}


def lock(*pins):
    return "".join(f"{pin} \\\n    --hash=sha256:{'0' * 64}\n" for pin in pins).encode()


# comparing


def test_moves():
    paths = ["licenses/GPL-3", "licenses/certifi-2026.1.1/LICENSE", "licenses/Py_YAML-6.0/bundled/x", "scripts/x-1/y"]
    assert licenses.moves(paths, lock("certifi==2026.1.1", "py-yaml==6.0")) == []
    moved = licenses.moves(paths, lock("certifi==2026.2.1"))
    assert [str(m) for m in moved] == ["Py_YAML 6.0 to nothing (no longer locked)", "certifi 2026.1.1 to 2026.2.1"]


def test_files_that_differ_only_in_versions_are_accepted():
    patch = "  patched with libxml2-2.15.0-backport1.patch from the certifi source release\n"
    new = tree(NEW, lib="2.15.0", extra=patch)
    assert licenses.compare(tree(OLD), new, lock(f"certifi=={NEW}")) == []
    changed = licenses.changes(tree(OLD), new)
    assert changed == {
        f"licenses/certifi-{OLD}/bundled/SOURCES": None,
        f"licenses/certifi-{OLD}/bundled/libxml2/Copyright": None,
        f"licenses/certifi-{NEW}/bundled/SOURCES": sources(NEW, lib="2.15.0", extra=patch),
        f"licenses/certifi-{NEW}/bundled/libxml2/Copyright": b"MIT\n",
    }


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        ({f"licenses/certifi-{NEW}/bundled/libxml2/Copyright": b"GPL\n"}, "has another text than"),
        ({f"licenses/certifi-{NEW}/bundled/zlib/LICENSE": b"zlib\n"}, "bundled/zlib/LICENSE is new"),
        ({f"licenses/certifi-{NEW}/bundled/libxml2/Copyright": None}, "has no new version"),
        ({"licenses/GPL-3": b"other\n"}, "has another text than"),
        ({"licenses/GPL-3": None}, "licenses/GPL-3 has no new version"),
        ({f"licenses/certifi-{NEW}/bundled/SOURCES": sources(NEW).replace(b"libxml2 2", b"libxslt 2")}, "in more than versions"),
        ({f"licenses/certifi-{NEW}/bundled/SOURCES": sources(NEW, extra="zlib 1.4\n")}, "in more than versions"),
        ({f"licenses/certifi-{NEW}/bundled/SOURCES": sources(NEW).replace(b"gnome.org", b"example.org")}, "in more than versions"),
        ({f"licenses/certifi-{NEW}/bundled/SOURCES": sources(NEW).replace(b"sources/libxml2", b"fork/libxml2")}, "in more than versions"),
        ({f"licenses/certifi-{NEW}/bundled/SOURCES": sources(NEW).replace(b"https://down", b"https://a@down")}, "in more than versions"),
        ({f"licenses/certifi-{NEW}/bundled/SOURCES": sources(NEW).replace(b"MPL-2.0", b"MPL-1.1")}, "in more than versions"),
        ({f"licenses/certifi-{NEW}/bundled/SOURCES": sources(NEW, extra="  patched with https://x.org/a.patch from the x source release\n")}, "in more"),
        ({f"licenses/certifi-{NEW}/bundled/SOURCES": sources(NEW) + b"zlib is GPL-licensed\n"}, "in more than versions"),
        ({f"licenses/certifi-{OLD}/bundled/SOURCES": sources(OLD)}, "wrote no directory for certifi 2026.2.1"),
    ],
)
def test_any_other_difference_needs_a_person(change, problem):
    new = {**tree(NEW), **change}
    new = {path: content for path, content in new.items() if content is not None}
    assert any(problem in p for p in licenses.compare(tree(OLD), new, lock(f"certifi=={NEW}")))


def test_versions_of_crates_do_not_count():
    def crates(version, *directories):
        base = f"licenses/certifi-{version}/bundled"
        return {f"{base}/{directory}/LICENSE-MIT": text for directory, text in directories}

    old = crates(OLD, ("libc-0.2.177", b"a"), ("rust-std-1.96.0/adler2-2.0.1", b"b"), ("syn-1.0.9", b"c"), ("syn-2.0.1", b"d"))
    new = crates(NEW, ("libc-0.2.185", b"a"), ("rust-std-1.99.0/adler2-2.1.0", b"b"), ("syn-1.0.9", b"c"), ("syn-2.1.0-rc.1", b"d"))
    assert licenses.compare(old, new, lock(f"certifi=={NEW}")) == []
    del new[f"licenses/certifi-{NEW}/bundled/syn-1.0.9/LICENSE-MIT"]
    problems = licenses.compare(old, new, lock(f"certifi=={NEW}"))
    assert f"licenses/certifi-{OLD}/bundled/syn-2.0.1/LICENSE-MIT has no new version" in problems

    def rust(version, commit, date):
        return {f"licenses/certifi-{version}/SOURCES": f'reads "rustc version 1.{date[3]}.0 ({commit} {date})"\n'.encode()}

    assert licenses.compare(rust(OLD, "0ef1bc386", "2025-11-09"), rust(NEW, "48a229cea", "2026-09-01"), lock(f"certifi=={NEW}")) == []


@pytest.mark.parametrize(
    ("path", "valid"),
    [
        ("licenses/lxml-6.2.1/bundled/zlib/LICENSE", True),
        ("licenses/rpds-py-2026.9.1/bundled/pyo3-0.29.3/LICENSE-MIT", True),
        ("licenses/GPL-3", False),
        ("licenses/lxml-6.2.1", False),
        ("licenses/lxml/LICENSE", False),
        ("licenses/lxml-6.2.1/../../.github/workflows/build.yml", False),
        ("licenses/../x-1/y", False),
        ("scripts/x-1/y", False),
        (".github/licenses/x-1/y", False),
        ("licenses/x-1/y\n", False),
    ],
)
def test_paths(path, valid):
    assert licenses.is_path(path) is valid


def test_read_tree_refuses_links(tmp_path):
    (tmp_path / "licenses" / "a-1").mkdir(parents=True)
    (tmp_path / "licenses" / "a-1" / "LICENSE").write_bytes(b"MIT\n")
    assert licenses.read_tree(tmp_path) == {"licenses/a-1/LICENSE": b"MIT\n"}
    (tmp_path / "licenses" / "a-1" / "link").symlink_to("/etc/passwd")
    with pytest.raises(RcError, match="neither a file nor a directory"):
        licenses.read_tree(tmp_path)


# wheels


def wheel(version, files=("licenses/LICENSE",), text="MIT\n", metadata="License-Expression: MIT\n"):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("certifi/core.py", "")
        archive.writestr(f"certifi-{version}.dist-info/METADATA", f"Metadata-Version: 2.4\nName: certifi\n{metadata}\nbody\n")
        for name in files:
            archive.writestr(f"certifi-{version}.dist-info/{name}", text)
    return out.getvalue()


class Index:
    """PyPI's index and file host for certifi; it wraps another transport."""

    def __init__(self, wheels, transport=None, tag="cp314-cp314-musllinux_1_2_x86_64"):
        self.files, self.urls, self.transport = [], {}, transport
        for version, content in wheels.items():
            for filename, data in ((f"certifi-{version}-{tag}.whl", content), (f"certifi-{version}-cp314-cp314-win_amd64.whl", b"")):
                url = f"https://files.pythonhosted.org/packages/{filename}"
                self.urls[url] = data
                self.files.append({"filename": filename, "url": url, "hashes": {"sha256": hashlib.sha256(data).hexdigest()}})

    def request(self, method, url, headers, body=None):
        if url == "https://pypi.org/simple/certifi/":
            return _json(200, {"files": self.files})
        if url in self.urls:
            response = _json(200, {})
            response.body = self.urls[url]
            return response
        return self.transport.request(method, url, headers, body)

    def lock(self, version):
        digests = [f["hashes"]["sha256"] for f in self.files if f["filename"].startswith(f"certifi-{version}-")]
        return (f"certifi=={version} \\\n" + " \\\n".join(f"    --hash=sha256:{d}" for d in digests) + "\n").encode()


def wheel_problems(old, new, **kw):
    index = Index({OLD: old, NEW: new}, **kw)
    moved = [licenses.Move("certifi", OLD, (NEW,))]
    return licenses.check_wheels(index, moved, index.lock(OLD), index.lock(NEW), "3.14")


def test_wheels_that_declare_the_same_license():
    # The wheel's own files are copied into the image from the wheel, so their text may change.
    assert wheel_problems(wheel(OLD), wheel(NEW, text="MIT, 2026\n")) == []


@pytest.mark.parametrize(
    ("new", "problem"),
    [
        ({"files": ()}, "other license files"),
        ({"files": ("licenses/LICENSE", "licenses/NOTICE")}, "other license files"),
        ({"metadata": "License-Expression: GPL-3.0-only\n"}, "another License field"),
        ({"metadata": "License-Expression: MIT\nClassifier: License :: OSI Approved :: MIT License\n"}, "other license classifiers"),
    ],
)
def test_wheels_that_declare_another_license(new, problem):
    problems = wheel_problems(wheel(OLD), wheel(NEW, **new))
    assert len(problems) == 1 and problem in problems[0]


def test_wheel_must_match_the_lock():
    index = Index({OLD: wheel(OLD), NEW: wheel(NEW)})
    moved, old, new = [licenses.Move("certifi", OLD, (NEW,))], index.lock(OLD), index.lock(NEW)
    index.urls = {url: data + b"x" if NEW in url else data for url, data in index.urls.items()}
    with pytest.raises(RcError, match="does not match its sha256"):
        licenses.check_wheels(index, moved, old, new, "3.14")
    with pytest.raises(RcError, match="no wheel of certifi 2026.1.1"):
        licenses.check_wheels(index, moved, lock(f"certifi=={OLD}"), new, "3.14")
    assert licenses.check_wheels(index, [licenses.Move("certifi", OLD, ())], old, new, "3.14") == [
        "the lock moves certifi 2026.1.1 to nothing (no longer locked)"
    ]


@pytest.mark.parametrize(
    ("tag", "expected"),
    [
        ("cp314-cp314-manylinux_2_26_x86_64.manylinux_2_28_x86_64", True),
        ("cp314-cp314-musllinux_1_2_aarch64", True),
        ("cp310-abi3-manylinux2014_aarch64", True),
        ("py3-none-any", True),
        ("py2.py3-none-any", True),
        ("cp315-abi3-manylinux2014_aarch64", False),
        ("cp314-cp314t-manylinux2014_aarch64", False),
        ("cp313-cp313-manylinux2014_x86_64", False),
        ("cp314-cp314-manylinux2014_s390x", False),
        ("cp314-cp314-macosx_11_0_x86_64", False),
        ("pp311-pypy311_pp73-manylinux2014_x86_64", False),
    ],
)
def test_wheels_the_images_may_install(tag, expected):
    assert licenses._installable(f"certifi-1.0-{tag}.whl", "3.14") is expected


# the reconcile pass


def held_world(script=True):
    """A world in which a new lock of streamlink moves certifi, whose license files are kept."""
    world = World(lock_date=NOW - timedelta(days=8))
    index = Index({OLD: wheel(OLD), NEW: wheel(NEW)}, world.router)

    def compiled(recipe, version, generation):
        plain = lock_bytes(recipe, version, generation)
        if recipe != LOCKS["streamlink"][0]:
            return plain
        pinned = (OLD, NEW)[generation]
        return plain[: plain.index(b"certifi==")] + index.lock(pinned)

    world.lock = lambda recipe, version: compiled(recipe, version, 0 if recipe != LOCKS["streamlink"][0] else 1)
    files = {**tree(OLD), "requirements.lock": compiled(LOCKS["streamlink"][0], "8.6.1", 0)}
    if script:
        files[licenses.SCRIPT] = b"print()\n"
    world.github.push(REPO, files, date=NOW - timedelta(days=8))
    world.github.push(f"{ORG}/ci", {".github/workflows/licenses.yml": b"name: Licenses\n"})
    world.router = index
    return world


def refreshes(world):
    return [inputs for repo, workflow, inputs in world.github.dispatches if (repo, workflow) == (f"{ORG}/ci", "licenses.yml")]


def test_pass_starts_the_refresh_once():
    world = held_world()
    outcome = world.run()
    assert [(a.kind, a.repo) for a in outcome.actions if a.kind in ("licenses", "commit") and "streamlink " in a.title] == [
        ("licenses", f"{ORG}/ci")
    ]
    started = refreshes(world)
    assert len(started) == 1 and started[0]["package"] == "streamlink"
    assert re.fullmatch(r"licenses-[0-9a-f]{20}", started[0]["want"])
    assert "upstream" not in outcome.notes.items

    title = f"Licenses streamlink {started[0]['want']}"
    world.github.add_run(f"{ORG}/ci", title, status="in_progress")
    outcome = world.run()
    assert len(refreshes(world)) == 1 and "upstream" not in outcome.notes.items
    assert "streamlink: licenses.yml is already queued or running" in outcome.log


def test_failed_refresh_is_reported_and_tried_again_later():
    world = held_world()
    world.run()
    title = f"Licenses streamlink {refreshes(world)[0]['want']}"
    run = world.github.add_run(f"{ORG}/ci", title, conclusion="failure")
    outcome = world.run()
    note = next(n for n in outcome.notes.items["upstream"] if n.startswith("`streamlink`"))
    assert '"Update streamlink dependencies" was not committed' in note and "moves certifi 2026.1.1 to 2026.2.1" in note
    assert f"https://github.com/{ORG}/ci/actions/runs/{run['id']}" in note and "Next attempt after 2026-09-24 18:00 UTC" in note
    assert len(refreshes(world)) == 1

    outcome = world.run(now=NOW + timedelta(hours=6))
    assert len(refreshes(world)) == 2
    assert any("Next attempt now" in n for n in outcome.notes.items["upstream"])

    # a new commit in the repository is a new request
    world.github.push(REPO, {"README.md": b"x\n"}, date=NOW)
    outcome = world.run()
    assert len(refreshes(world)) == 3 and refreshes(world)[2]["want"] != refreshes(world)[0]["want"]
    assert "upstream" not in outcome.notes.items


def test_commit_made_during_the_pass_is_not_reported():
    world = held_world()
    world.run()
    world.github.add_run(f"{ORG}/ci", f"Licenses streamlink {refreshes(world)[0]['want']}")
    rec = world.reconciler(dry_run=False)
    rec.load()
    world.github.push(REPO, {"README.md": b"x\n"})
    rec.check_upstream()
    assert "upstream" not in rec.notes.items and len(refreshes(world)) == 1
    assert "streamlink: licenses.yml has just updated it" in rec.log


def test_wheel_that_left_the_lock_needs_a_person():
    world = held_world()
    plain = world.lock
    world.lock = lambda recipe, version: plain(recipe, version).replace(b"certifi==", b"idna==")
    outcome = world.run()
    assert any("to nothing (no longer locked)" in n for n in outcome.notes.items["upstream"]) and not refreshes(world)


def test_runs_that_anyone_can_name_do_not_count():
    world = held_world()
    world.run()
    title = f"Licenses streamlink {refreshes(world)[0]['want']}"
    world.github.add_run(f"{ORG}/ci", title, status="in_progress", event="pull_request")
    world.run()
    assert len(refreshes(world)) == 2


def test_refresh_needs_the_script_and_the_workflow():
    world = held_world(script=False)
    outcome = world.run()
    assert any("has no `scripts/bundled-licenses.py`" in n for n in outcome.notes.items["upstream"]) and not refreshes(world)
    world = held_world()
    world.github.push(f"{ORG}/ci", {})
    del world.github.trees[world.github.commits[world.github.heads[f"{ORG}/ci"]]["tree"]][".github/workflows/licenses.yml"]
    outcome = world.run()
    assert any("In the package repository, regenerate the lock" in n for n in outcome.notes.items["upstream"])


# the workflow


def outputs(path):
    lines = path.read_text().splitlines()
    return {lines[i].split("<<")[0]: lines[i + 1] for i in range(0, len(lines), 3)}


def write(root, files):
    for path, content in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_bytes(content)


@pytest.fixture
def workflow(tmp_path, monkeypatch):
    """Run the commands of licenses.yml on a world; returns the exit code of each and the outputs."""
    world = held_world()
    monkeypatch.setattr(cli, "_reconciler", lambda args, dry_run: world.reconciler(dry_run=dry_run))
    monkeypatch.setattr(cli, "UrllibTransport", lambda **kw: world.router)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setenv("RC_WRITE_TOKEN", "write-token")

    def run(new=None, tamper=None):
        out = tmp_path / "plan"
        codes = [cli.main(["plan-licenses", "--output-dir", str(out), "--", "streamlink"])]
        values = outputs(tmp_path / "output")
        if codes == [0] and values["due"] == "true":
            write(tmp_path / "package", world.github.files(REPO, values["parent"]))
            write(tmp_path / "new", tree(NEW) if new is None else new)
            plan = out / "commits.json"
            if tamper:
                tamper(plan)
            args = ["--source", str(tmp_path / "package"), "--new", str(tmp_path / "new"), "--commit-file", str(tmp_path / "c.json")]
            codes.append(cli.main(["check-licenses", "--plan", str(plan), "--digest", values["digest"], *args]))
            if codes == [0, 0]:
                assert outputs(tmp_path / "output")["commit-repos"] == "streamlink"
                codes.append(cli.main(["apply-commits", str(tmp_path / "c.json")]))
        return codes, values

    run.world, run.out = world, tmp_path / "plan"
    return run


def test_workflow_commits_the_lock_with_its_license_files(workflow):
    head = workflow.world.github.heads[REPO]
    codes, values = workflow()
    assert codes == [0, 0, 0] and values["parent"] == head and values["name"] == "streamlink"
    assert (workflow.out / "files" / "requirements.lock").read_bytes().count(b"certifi==2026.2.1") == 1
    github = workflow.world.github
    commit = github.commits[github.heads[REPO]]
    assert commit["message"] == "Update streamlink dependencies" and commit["parents"] == [head]
    files = github.files(REPO)
    assert {p: c for p, c in files.items() if p.startswith("licenses/")} == tree(NEW)
    assert locks.pins(files["requirements.lock"])["certifi"] == {NEW} and licenses.SCRIPT in files
    # the next pass has nothing left to do
    assert not [a for a in workflow.world.run().actions if "streamlink:" in a.title or a.kind == "licenses"]
    assert workflow()[0] == [0]


def test_workflow_stops_when_a_license_changed(workflow, capsys):
    heads = dict(workflow.world.github.heads)
    assert workflow({**tree(NEW), f"licenses/certifi-{NEW}/bundled/libxml2/Copyright": b"GPL\n"})[0] == [0, 1]
    assert "has another text than" in capsys.readouterr().err
    assert workflow.world.github.heads == heads


def test_workflow_stops_when_the_wheels_changed(workflow, capsys):
    index = Index({OLD: wheel(OLD), NEW: wheel(NEW, files=())}, workflow.world.router.transport)
    plain = workflow.world.lock(LOCKS["streamlink"][0], "8.6.1")
    workflow.world.lock = lambda recipe, version: plain[: plain.index(b"certifi==")] + index.lock(NEW)
    workflow.world.router = index
    assert workflow()[0] == [1]
    assert "other license files" in capsys.readouterr().err and not workflow.out.exists()


def test_workflow_refuses_another_plan(workflow, capsys):
    def tamper(plan):
        data = json.loads(plan.read_text())
        data[0]["files"]["requirements.lock"] = "eA=="
        plan.write_text(json.dumps(data))

    heads = dict(workflow.world.github.heads)
    assert workflow(tamper=tamper)[0] == [0, 1]
    assert "is not the plan that was made" in capsys.readouterr().err
    assert workflow.world.github.heads == heads


def test_only_listed_packages_are_planned(workflow, tmp_path):
    for name in ("ci", "../ci", "streamlink-ffmpeg", ""):
        assert cli.main(["plan-licenses", "--output-dir", str(tmp_path / "x"), "--", name]) == 1


# commits


def test_commits_may_write_and_delete_kept_license_files(tmp_path):
    files = {"requirements.lock": b"x", "licenses/lxml-6.2.1/LICENSE": b"MIT\n", "licenses/lxml-6.1.3/LICENSE": None}
    planned = [commits.planned("yt-dlp", "a" * 40, "Update", files)]
    commits.dump(planned, tmp_path / "commits.json", ("yt-dlp",))
    assert commits.load(tmp_path / "commits.json", ("yt-dlp",)) == planned


@pytest.mark.parametrize(
    ("name", "path"),
    [
        ("yt-dlp", "package.yml"),
        ("yt-dlp", "requirements.lock"),
        ("yt-dlp", "licenses/GPL-3"),
        ("yt-dlp", ".github/workflows/build.yml"),
        ("yt-dlp-ffmpeg", "licenses/lxml-6.1.3/LICENSE"),
        ("yt-dlp-ffmpeg", "combo.yml"),
    ],
)
def test_commits_may_not_delete_anything_else(name, path):
    with pytest.raises(RcError):
        commits.check(commits.planned(name, "a" * 40, "Update", {path: None}), ("yt-dlp",))


def test_commits_may_carry_many_license_files_but_few_others():
    kept = {f"licenses/x-{v}/bundled/crate{i}-1.{v}/LICENSE": c for v, c in ((1, None), (2, b"MIT\n")) for i in range(200)}
    assert commits.check(commits.planned("yt-dlp", "a" * 40, "Update", {"requirements.lock": b"x", **kept}), ("yt-dlp",))
    for files in ({f"f{i}": b"x" for i in range(51)}, {f"licenses/x-1/{i}": b"x" for i in range(601)}):
        with pytest.raises(RcError, match="more than 50 files"):
            commits.check(commits.planned("yt-dlp", "a" * 40, "Update", files), ("yt-dlp",))


@pytest.mark.parametrize("change", [{"name": "yt-dlp\n"}, {"parent": "a" * 40 + "\n"}, {"files": {"requirements.lock\n": "eA=="}}])
def test_values_with_a_trailing_newline_are_refused(change):
    with pytest.raises(RcError):
        commits.check({**commits.planned("yt-dlp", "a" * 40, "Update", {"requirements.lock": b"x"}), **change}, ("yt-dlp",))


def test_files_the_repository_has_are_not_uploaded_again():
    world = World()
    head = world.github.push(REPO, {"licenses/a-1/LICENSE": b"MIT\n"})
    before = len(world.github.requests)
    GitHub(world.router, "token").commit(REPO, head, {"licenses/a-2/LICENSE": b"MIT\n", "licenses/a-2/SOURCES": b"new\n"}, "Update")
    uploads = [url for method, url, _, _ in world.github.requests[before:] if method == "POST" and url.endswith("/git/blobs")]
    assert len(uploads) == 1 and world.github.files(REPO)["licenses/a-2/LICENSE"] == b"MIT\n"


def test_deletion_in_the_git_api():
    world = World()
    head = world.github.push(REPO, {"licenses/a-1/LICENSE": b"MIT\n", "README.md": b"x\n"})
    GitHub(world.router, "token").commit(REPO, head, {"licenses/a-1/LICENSE": None, "licenses/a-2/LICENSE": b"MIT\n"}, "Update")
    files = world.github.files(REPO)
    assert "licenses/a-1/LICENSE" not in files and files["licenses/a-2/LICENSE"] == b"MIT\n" and files["README.md"] == b"x\n"
