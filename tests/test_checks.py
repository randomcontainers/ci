import pytest

from rc import checks
from rc.checks import Report
from rc.docker import Docker, Result
from rc.errors import RcError

EXPECT = {
    "entrypoint": ["tini", "--", "yt-dlp"],
    "cmd": ["--help"],
    "env": {"LANG": "C.UTF-8", "XDG_CACHE_HOME": "/cache", "PYTHONUNBUFFERED": "1"},
    "user": "1000:1000",
    "workdir": "/work",
    "packages": {"yt-dlp": "2026.08.19"},
    "extra_packages": [],
    "os_version": "26.04",
}
LABELS = {"org.opencontainers.image.version": "2026.08.19", "com.randomcontainers.variant": "slim"}

PROBE = """
@@section os-release
PRETTY_NAME="Ubuntu Resolute"
VERSION_ID="26.04"

@@section alpine-release

@@section installed
apt
bash
ca-certificates
python3
tini
tzdata

@@section dirs
/work 1777
/cache 1777

@@section meta
yt-dlp version present
yt-dlp runtime-deps present
yt-dlp source present
yt-dlp licenses 3
yt-dlp version-value 2026.08.19

@@section runtime-deps
python3

@@section bin
link yt-dlp /usr/local/lib/yt-dlp/bin/yt-dlp

@@section elf
"""


def config(**over):
    base = {
        "Entrypoint": ["tini", "--", "yt-dlp"],
        "Cmd": ["--help"],
        "Env": ["PATH=/usr/bin", "LANG=C.UTF-8", "XDG_CACHE_HOME=/cache", "PYTHONUNBUFFERED=1"],
        "User": "1000:1000",
        "WorkingDir": "/work",
        "Labels": dict(LABELS),
    }
    base.update(over)
    return base


def run_all(probe=PROBE, base_set=frozenset({"apt", "bash"}), extra=(), packages=None):
    report = Report()
    sections = checks.parse_sections(probe)
    checks.check_os(sections, "debian", "26.04", report)
    checks.check_packages(sections, set(base_set), list(extra), report)
    checks.check_metadata(sections, packages or EXPECT["packages"], report)
    checks.check_dirs(sections, report)
    checks.check_bin(sections, report)
    checks.check_elf(sections, report)
    return report


def test_clean_image_passes():
    report = Report()
    checks.check_config(config(), EXPECT, LABELS, report)
    assert report.problems == []
    assert run_all().problems == []


def test_config_mismatches():
    report = Report()
    labels = dict(LABELS, **{"com.randomcontainers.package": "ffmpeg"})
    checks.check_config(
        config(
            Entrypoint=["yt-dlp"],
            User="root",
            Env=["LANG=C"],
            Volumes={"/work": {}},
            Labels=labels,
        ),
        EXPECT,
        LABELS,
        report,
    )
    text = "\n".join(report.problems)
    assert "entrypoint" in text and "user is 'root'" in text and "environment LANG" in text
    assert "volumes" in text and "unexpected label com.randomcontainers.package" in text


def test_inherited_oci_label_is_a_warning():
    report = Report()
    checks.check_config(config(Labels=dict(LABELS, **{"org.opencontainers.image.ref.name": "ubuntu"})), EXPECT, LABELS, report)
    assert report.problems == [] and report.warnings


def test_os_version():
    report = Report()
    checks.check_os(checks.parse_sections("@@section alpine-release\n3.23.4\n"), "alpine", "3.24", report)
    assert report.problems
    report = Report()
    checks.check_os(checks.parse_sections("@@section alpine-release\n3.24.2\n"), "alpine", "3.24", report)
    assert report.problems == []


def test_packages_must_match_runtime_deps():
    probe = PROBE.replace("python3\ntini", "python3\ntini\ncurl").replace("@@section runtime-deps\npython3", "@@section runtime-deps\npython3\nlibfoo1")
    text = "\n".join(run_all(probe).problems)
    assert "not installed: libfoo1" in text
    assert "not listed in any runtime-deps file: curl" in text


def test_apk_world_constraints_are_ignored():
    probe = PROBE.replace("python3\ntini", "python3>=3.14\ntini")
    assert run_all(probe).problems == []


def test_extra_packages_count_as_expected():
    probe = PROBE.replace("python3\ntini", "python3\ntini\ndeno")
    assert run_all(probe, extra=["deno"]).problems == []


def test_metadata_problems():
    probe = PROBE.replace("yt-dlp source present", "yt-dlp source missing").replace("licenses 3", "licenses 0")
    probe = probe.replace("version-value 2026.08.19", "version-value 2026.07.04")
    probe = probe.replace("@@section runtime-deps", "ffmpeg version present\n@@section runtime-deps")
    text = "\n".join(run_all(probe).problems)
    assert "yt-dlp/source is missing" in text
    assert "no license files" in text
    assert "expected '2026.08.19'" in text
    assert "ffmpeg belongs to no package" in text
    assert "yt-dlp/version" in text


def test_missing_member_metadata():
    text = "\n".join(run_all(packages={"yt-dlp": "2026.08.19", "ffmpeg": "9.0.2"}).problems)
    assert "randomcontainers/ffmpeg is missing" in text


def test_dirs():
    assert run_all(PROBE.replace("/cache 1777", "/cache 755")).problems == ["/cache has mode 755, expected 1777"]


def test_bin_rules():
    probe = PROBE.replace(
        "link yt-dlp /usr/local/lib/yt-dlp/bin/yt-dlp",
        "link yt-dlp /usr/local/lib/yt-dlp/bin/yt-dlp\nlink python3 /usr/bin/python3.14\nfile pip\ndangling old",
    )
    text = "\n".join(run_all(probe).problems)
    assert "python3 must not be exposed" in text
    assert "points outside /usr/local" in text
    assert "pip must not be exposed" in text
    assert "old is a dangling symlink" in text


def test_elf_failures_but_not_python_symbols():
    probe = PROBE + (
        "@@file /usr/local/lib/yt-dlp/lib/python3.14/site-packages/lxml/etree.so\n"
        "\t/lib/ld-musl-x86_64.so.1 (0x7f)\n"
        "Error relocating /usr/local/lib/yt-dlp/lib/python3.14/site-packages/lxml/etree.so: PyDict_Next: symbol not found\n"
        "Error relocating /usr/local/lib/yt-dlp/lib/python3.14/site-packages/lxml/etree.so: _PyObject_GC_New: symbol not found\n"
        "@@file /usr/local/bin/ffmpeg\n"
        "\tlibx264.so.164 => not found\n"
        "@@file /usr/local/lib/ImageMagick-7/modules/coders/heic.so\n"
        "Error relocating /usr/local/lib/ImageMagick-7/modules/coders/heic.so: heif_init: symbol not found\n"
        "@@file /usr/local/lib/libfoo.so\n"
        "Error loading shared library libbar.so.2: No such file or directory (needed by /usr/local/lib/libfoo.so)\n"
    )
    problems = run_all(probe).problems
    assert len(problems) == 3
    assert not any("lxml" in p for p in problems)
    assert any("ffmpeg" in p and "libx264" in p for p in problems)
    assert any("heif_init" in p for p in problems)


PLUGINS = ["/usr/local/libexec/bcftools"]


def elf_problems(files, plugin_dirs=()):
    """check_elf problems for an elf section of (path, ldd lines) pairs."""
    probe = "@@section elf\n" + "".join(f"@@file {path}\n" + "".join(f"{line}\n" for line in lines) for path, lines in files)
    report = Report()
    checks.check_elf(checks.parse_sections(probe), report, plugin_dirs=plugin_dirs)
    return report.problems


def relocating(path, symbol):
    return f"Error relocating {path}: {symbol}: symbol not found"


def test_elf_accepts_missing_symbols_in_plugins():
    plugin = "/usr/local/libexec/bcftools/fill-tags.so"
    nested = "/usr/local/libexec/bcftools/extra/split-vep.so"
    files = [
        (plugin, ["\t/lib/ld-musl-x86_64.so.1 (0x7f)", relocating(plugin, "bcf_hdr_append"), relocating(plugin, "bcftools_version")]),
        (nested, [relocating(nested, "hts_open")]),
    ]
    assert elf_problems(files, PLUGINS) == []
    problems = elf_problems(files)
    assert len(problems) == 2 and "bcftools_version" in problems[0]


@pytest.mark.parametrize(
    "path",
    [
        "/usr/local/bin/bcftools",
        "/usr/local/libexec/bcftools/helper",
        "/usr/local/libexec/bcftools/libhelper.so.1",
        "/usr/local/libexec/bcftools-extra/fill-tags.so",
        "/usr/local/libexec/bcftools/../evil.so",
        "/usr/local/libexec/fill-tags.so",
    ],
)
def test_elf_plugin_rule_covers_only_so_files_in_the_directories(path):
    problems = elf_problems([(path, [relocating(path, "hts_open")])], PLUGINS)
    assert len(problems) == 1 and "hts_open" in problems[0]


@pytest.mark.parametrize(
    "line",
    [
        "Error loading shared library libgsl.so.28: No such file or directory (needed by /usr/local/libexec/bcftools/peakfit.so)",
        "\tlibgsl.so.28 => not found",
    ],
)
def test_elf_plugins_still_need_their_libraries(line):
    plugin = "/usr/local/libexec/bcftools/peakfit.so"
    problems = elf_problems([(plugin, [line, relocating(plugin, "gsl_vector_alloc")])], PLUGINS)
    assert len(problems) == 1 and "libgsl.so.28" in problems[0]


class FakeDocker:
    def __init__(self, probe, layers=None):
        self.probe = probe
        self.images = layers or {}

    def layers(self, image):
        return self.images[image]

    def inspect(self, image):
        return config()

    def exists(self, image):
        return True

    def shell(self, image, script, **kw):
        if script == checks.BASE_SCRIPT:
            return Result(0, "apt\nbash\n", "")
        return Result(0, self.probe, "")


def test_check_image_reads_the_plugin_dirs_from_the_plan():
    plugin = "/usr/local/libexec/yt-dlp/plugin.so"
    docker = FakeDocker(PROBE + f"@@file {plugin}\n{relocating(plugin, 'hts_open')}\n")
    target = {"expect": dict(EXPECT), "labels": LABELS, "distro_base": "ubuntu:26.04", "family": "debian"}
    assert len(checks.check_image(docker, "img", target).problems) == 1
    target["expect"]["plugin_dirs"] = ["/usr/local/libexec/yt-dlp"]
    assert checks.check_image(docker, "img", target).problems == []


UPDATED = "local/yt-dlp:base-ubuntu"
SLIM = {"expect": EXPECT, "labels": LABELS, "distro_base": "ubuntu:26.04@sha256:" + "a" * 64, "family": "debian"}


@pytest.mark.parametrize(
    "layers,ok",
    [
        (["base", "updates", "files", "packages"], True),
        (["base", "updates"], True),
        (["base", "files", "packages"], False),
        (["base"], False),
        ([], False),
    ],
)
def test_slim_starts_with_the_layers_of_the_updated_base(layers, ok):
    docker = FakeDocker(PROBE, {"img": layers, UPDATED: ["base", "updates"]})
    expected = [] if ok else [f"not built on {UPDATED}, so the distro updates in it are missing"]
    assert checks.check_image(docker, "img", SLIM, UPDATED).problems == expected


def test_a_base_without_layers_is_a_problem():
    docker = FakeDocker(PROBE, {"img": ["base"], UPDATED: []})
    assert len(checks.check_image(docker, "img", SLIM, UPDATED).problems) == 1


def test_packages_are_compared_with_the_updated_base():
    # An update can add packages to the base and mark them as installed by hand.
    docker = FakeDocker(PROBE.replace("tini\n", "tini\nsuccessor\n", 1), {"img": ["base", "updates"], UPDATED: ["base", "updates"]})
    published = docker.shell
    docker.shell = lambda image, script, **kw: Result(0, "apt\nbash\nsuccessor\n", "") if image == UPDATED else published(image, script, **kw)
    assert checks.check_image(docker, "img", SLIM, UPDATED).problems == []
    assert checks.check_image(docker, "img", SLIM).problems == ["installed but not listed in any runtime-deps file: successor"]


def test_layers_come_from_docker_inspect(monkeypatch):
    calls = []

    def run(self, args, **kw):
        calls.append(args)
        return Result(0, '["sha256:1","sha256:2"]\n', "") if args[-1] == "img" else Result(1, "", "No such image")

    monkeypatch.setattr(Docker, "_run", run)
    assert Docker().layers("img") == ["sha256:1", "sha256:2"]
    assert calls == [["image", "inspect", "--format", "{{json .RootFS.Layers}}", "img"]]
    with pytest.raises(RcError, match="cannot inspect missing"):
        Docker().layers("missing")


def test_probe_script_is_posix_sh():
    script = checks.PROBE_SCRIPT
    assert "[[" not in script and "<(" not in script and "pipefail" not in script
    assert "/usr/local/share/randomcontainers/*/" in script


def test_common_packages_are_required():
    report = run_all(probe=PROBE.replace("tzdata\n", ""))
    assert report.problems == ["not installed, though every image needs them: tzdata"]
    assert run_all(probe=PROBE.replace("tzdata\n", ""), base_set={"apt", "bash", "tzdata"}).problems == []
