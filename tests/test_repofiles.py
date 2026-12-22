import yaml

from conftest import FIXTURES
from rc import repofiles
from rc.config import parse_package

GOOD = """# syntax=docker/dockerfile:1
ARG BASE_IMAGE
FROM --platform=$BUILDPLATFORM ${BASE_IMAGE} AS build
ARG VERSION
ARG SOURCE_SHA256
RUN true
FROM ${BASE_IMAGE} AS slim
"""


def write(root, files):
    root.mkdir(exist_ok=True)
    for name, text in files.items():
        (root / name).write_text(text)
    return root


def test_conforming_repository(tmp_path, packages, distros):
    root = write(tmp_path / "ffmpeg", {"Dockerfile.ubuntu": GOOD, "Dockerfile.alpine": GOOD})
    assert repofiles.package_problems(packages["ffmpeg"], root, distros) == []


def test_contract_problems(tmp_path, packages, distros):
    root = write(
        tmp_path / "ffmpeg",
        {"Dockerfile.ubuntu": GOOD.replace("ARG SOURCE_SHA256\n", "").replace("AS slim", "AS runtime")},
    )
    problems = repofiles.package_problems(packages["ffmpeg"], root, distros)
    assert problems == [
        "Dockerfile.ubuntu does not declare ARG SOURCE_SHA256",
        "Dockerfile.ubuntu: the last stage must be named slim",
        "Dockerfile.alpine is missing",
    ]


def test_combo_requirements_file(tmp_path, packages, distros):
    plain = GOOD.replace("ARG SOURCE_SHA256\n", "")
    root = write(tmp_path / "yt-dlp", {"Dockerfile.ubuntu": plain, "Dockerfile.alpine": plain})
    problems = repofiles.package_problems(packages["yt-dlp"], root, distros)
    assert problems == ["combo yt-dlp-ffmpeg: requirements-deno.lock is missing"]
    (root / "requirements-deno.lock").write_text("")
    assert repofiles.package_problems(packages["yt-dlp"], root, distros) == []


def test_distro_releases_follow_distros_yml(tmp_path, distros):
    readme = "| `<version>-alpine3.24` | Alpine 3.24 |\n\nBuilt on Ubuntu 26.04 and Alpine 3.24.\n"
    files = {
        "Dockerfile.ubuntu": GOOD.replace("ARG BASE_IMAGE\n", "ARG BASE_IMAGE=ubuntu:26.04\n"),
        "Dockerfile.alpine": GOOD.replace("ARG BASE_IMAGE\n", "ARG BASE_IMAGE=alpine:3.24\n"),
        "README.md": readme,
    }
    root = write(tmp_path / "ffmpeg", files)
    assert repofiles.distro_problems(root, distros) == []

    files["Dockerfile.alpine"] = GOOD.replace("ARG BASE_IMAGE\n", "ARG BASE_IMAGE=alpine:3.23\n")
    files["README.md"] = readme.replace("alpine3.24", "alpine3.23")
    root = write(tmp_path / "ffmpeg", files)
    assert repofiles.distro_problems(root, distros) == [
        "Dockerfile.alpine: ARG BASE_IMAGE defaults to alpine:3.23, not alpine:3.24 from distros.yml",
        "README.md names alpine 3.23, but distros.yml builds on 3.24",
    ]


def test_git_and_extra_artifact_arguments(tmp_path, distros):
    data = yaml.safe_load((FIXTURES / "ffmpeg" / "package.yml").read_text())
    data["upstream"].pop("artifact")
    data["upstream"]["git"] = {"url": "https://github.com/FFmpeg/FFmpeg.git", "tag": "n{version}", "commit": "c" * 40}
    data["upstream"]["extra-artifacts"] = {
        "gts": {"version": "0.7.6", "url": "https://e.org/gts-{version}.tar.gz", "sha256": "a" * 64, "distros": ["alpine"]},
        "nv-codec": {"version": "13.0", "url": "https://e.org/nv-{version}.tar.gz", "sha256": "b" * 64},
    }
    package = parse_package(data, "package.yml", distros)
    plain = GOOD.replace("ARG SOURCE_SHA256\n", "")
    root = write(tmp_path / "ffmpeg", {"Dockerfile.ubuntu": plain, "Dockerfile.alpine": plain})
    assert repofiles.package_problems(package, root, distros) == [
        "Dockerfile.ubuntu does not declare ARG SOURCE_COMMIT",
        "Dockerfile.ubuntu does not declare ARG NV_CODEC_SHA256",
        "Dockerfile.alpine does not declare ARG SOURCE_COMMIT",
        "Dockerfile.alpine does not declare ARG GTS_SHA256",
        "Dockerfile.alpine does not declare ARG NV_CODEC_SHA256",
    ]
    ubuntu = plain.replace("ARG VERSION\n", "ARG VERSION\nARG SOURCE_COMMIT\nARG NV_CODEC_SHA256\n")
    alpine = ubuntu.replace("ARG VERSION\n", "ARG VERSION\nARG GTS_SHA256\n")
    root = write(tmp_path / "ffmpeg", {"Dockerfile.ubuntu": ubuntu, "Dockerfile.alpine": alpine})
    assert repofiles.package_problems(package, root, distros) == []


def test_pins_the_build_does_not_pass(tmp_path, packages, distros):
    # the Dockerfile downloads an extra artifact that package.yml does not declare
    extra = (
        "ARG LIBHEIF_VERSION\nARG LIBHEIF_SHA256\nARG CHECKED\nARG TOOL_COMMIT=abc\nARG TOOL_COMMIT\nARG NAME\n"
        "ADD --checksum=sha256:${CHECKED} https://e.org/libheif-${LIBHEIF_VERSION}.tar.gz /src/\n"
    )
    root = write(tmp_path / "ffmpeg", {"Dockerfile.ubuntu": GOOD.replace("RUN true\n", extra), "Dockerfile.alpine": GOOD})
    assert repofiles.package_problems(packages["ffmpeg"], root, distros) == [
        "Dockerfile.ubuntu: ARG CHECKED has no default and the build does not pass it",
        "Dockerfile.ubuntu: ARG LIBHEIF_SHA256 has no default and the build does not pass it",
        "Dockerfile.ubuntu: ARG LIBHEIF_VERSION has no default and the build does not pass it",
    ]
    data = yaml.safe_load((FIXTURES / "ffmpeg" / "package.yml").read_text())
    data["upstream"]["extra-artifacts"] = {
        "libheif": {"version": "1.23.5", "url": "https://e.org/libheif-{version}.tar.gz", "sha256": "a" * 64, "distros": ["ubuntu"]},
    }
    package = parse_package(data, "package.yml", distros)
    assert repofiles.package_problems(package, root, distros) == ["Dockerfile.ubuntu: ARG CHECKED has no default and the build does not pass it"]
    # a git build passes no SOURCE_SHA256
    data["upstream"].pop("artifact")
    data["upstream"].pop("extra-artifacts")
    data["upstream"]["git"] = {"url": "https://github.com/FFmpeg/FFmpeg.git", "tag": "n{version}", "commit": "c" * 40}
    good = GOOD.replace("ARG SOURCE_SHA256\n", "ARG SOURCE_SHA256\nARG SOURCE_COMMIT\n")
    root = write(tmp_path / "ffmpeg", {"Dockerfile.ubuntu": good, "Dockerfile.alpine": good})
    problems = repofiles.package_problems(parse_package(data, "package.yml", distros), root, distros)
    assert problems == [f"Dockerfile.{d}: ARG SOURCE_SHA256 has no default and the build does not pass it" for d in ("ubuntu", "alpine")]


def test_arguments_used_outside_their_stage(tmp_path, packages, distros):
    def problems(ubuntu):
        root = write(tmp_path / "ffmpeg", {"Dockerfile.ubuntu": ubuntu, "Dockerfile.alpine": GOOD})
        return repofiles.package_problems(packages["ffmpeg"], root, distros)

    # an ARG ends with its stage, and FROM does not count as a use
    used = "RUN set -eu; \\\n    # the version\n    echo \"${VERSION} ${BASE_IMAGE} ${HOME}\" > /out/version\n"
    second = "FROM ${BASE_IMAGE} AS build2\n"
    assert problems(GOOD.replace("RUN true\n", second + used)) == [
        "Dockerfile.ubuntu: line 7 uses BASE_IMAGE, but its stage has no ARG BASE_IMAGE above it",
        "Dockerfile.ubuntu: line 7 uses VERSION, but its stage has no ARG VERSION above it",
    ]
    assert problems(GOOD.replace("RUN true\n", second + "ARG VERSION\nARG BASE_IMAGE\n" + used)) == []
    # it does not reach the lines above it
    assert problems(GOOD.replace("RUN true\n", "RUN make -j\"${JOBS:-2}\"\nARG JOBS\n")) == [
        "Dockerfile.ubuntu: line 6 uses JOBS, but its stage has no ARG JOBS above it"
    ]
    # a stage built on another one has its arguments
    assert problems(GOOD.replace("RUN true\n", "FROM build AS more\nRUN echo $VERSION\n")) == []
    # values set by ENV or by the command itself, and escaped dollars
    own = 'RUN VERSION="$(cat version)"; echo "$VERSION"; for JOBS in 1 2; do echo "$JOBS"; done; echo "\\${BASE_IMAGE}"\n'
    assert problems(GOOD.replace("RUN true\n", second + own)) == []
    assert problems(GOOD.replace("RUN true\n", second + "ENV VERSION=1\nRUN echo $VERSION\n")) == []
