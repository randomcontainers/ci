"""Files a package repository needs next to its package.yml (docs/adding-a-package.md, "Files").

These are light text checks that fail early with a clear message; the
build and check-image cover the rest.
"""

import re
from pathlib import Path

from rc.config import Distros, Package

_ARG = re.compile(r"^\s*ARG\s+([A-Za-z_][A-Za-z0-9_]*)", re.M | re.I)
_ARG_LINE = re.compile(r"^\s*ARG\s+(.*)$", re.M | re.I)
_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_CHECKSUM = re.compile(r"--checksum=(\S+)")
_VARIABLE = re.compile(r"\$\{?([A-Za-z_][A-Za-z0-9_]*)")
# Build arguments with these endings pin what the build downloads or checks out.
_PINS = ("_SHA256", "_COMMIT", "_VERSION")
# rc bake passes these to every build; JOBS only when it is set.
_ALWAYS_PASSED = {"BASE_IMAGE", "VERSION", "SOURCE_DATE_EPOCH", "JOBS"}
_BASE_DEFAULT = re.compile(r"^\s*ARG\s+BASE_IMAGE\s*=\s*(\S+)", re.M | re.I)
_STAGE = re.compile(r"^FROM\s+(?:--\S+\s+)*(\S+)(?:\s+AS\s+(\S+))?", re.I)
_USE = re.compile(r"(?<![\\$])\$\{?([A-Za-z_][A-Za-z0-9_]*)")
_ASSIGNED = re.compile(r"(?:\b(?:for|read(?:\s+-r)?)\s+|(?<![\w$\{]))([A-Za-z_][A-Za-z0-9_]*)(?==|\s+in\b|\s*;)")
_FROM = re.compile(r"^\s*FROM\s+(?:--\S+\s+)*\S+(?:\s+AS\s+(\S+))?\s*$", re.M | re.I)


def package_problems(package: Package, directory: Path, distros: Distros) -> list[str]:
    problems = []
    common = ["BASE_IMAGE", "VERSION"]
    if package.upstream.artifact:
        common.append("SOURCE_SHA256")
    if package.upstream.git:
        common.append("SOURCE_COMMIT")
    for distro in distros.items:
        name = f"Dockerfile.{distro.id}"
        path = directory / name
        if not path.is_file():
            problems.append(f"{name} is missing")
            continue
        text = path.read_text(encoding="utf-8")
        declared = set(_ARG.findall(text))
        extras = [e for e in package.upstream.extra_artifacts if e.used_on(distro.id)]
        required = common + [f"{e.prefix}_SHA256" for e in extras]
        for arg in required:
            if arg not in declared:
                problems.append(f"{name} does not declare ARG {arg}")
        passed = _ALWAYS_PASSED | set(common) | {arg for e in extras for arg in e.build_args(package.version)}
        problems += [f"{name}: ARG {arg} has no default and the build does not pass it" for arg in _unpassed(text, passed)]
        problems += [f"{name}: {where} uses {arg}, but its stage has no ARG {arg} above it" for where, arg in _undeclared(text, passed)]
        stages = _FROM.findall(text)
        if not stages or stages[-1].lower() != "slim":
            problems.append(f"{name}: the last stage must be named slim")
    for combo in package.combos:
        for _, extras in combo.extras:
            if extras.requirements and not (directory / extras.requirements).is_file():
                problems.append(f"combo {combo.name}: {extras.requirements} is missing")
    return problems


def _unpassed(text: str, passed: set[str]) -> list[str]:
    """ARGs without a default that pin a download or checkout, which the build does not pass.

    These are ARGs used in a `--checksum=` flag or named like a pin. Without
    this check such an ARG is empty and only the build fails, in `ADD
    --checksum` or when the checkout is compared with it.
    """
    declared, defaulted = set(), set()
    for line in _ARG_LINE.findall(text):
        for token in line.split():
            arg, eq, _ = token.partition("=")
            if _NAME.fullmatch(arg):
                declared.add(arg)
                if eq:
                    defaulted.add(arg)
    checked = {v for flag in _CHECKSUM.findall(text) for v in _VARIABLE.findall(flag)}
    return sorted(a for a in declared - defaulted - passed if a in checked or a.endswith(_PINS))


def distro_problems(directory: Path, distros: Distros) -> list[str]:
    """Distro releases named in the Dockerfiles and README.md that distros.yml does not build on.

    The build always passes BASE_IMAGE, so a stale default or README only
    shows when someone builds locally or reads the tag table.
    """
    problems = []
    for distro in distros.items:
        path = directory / f"Dockerfile.{distro.id}"
        if not path.is_file():
            continue
        for value in _BASE_DEFAULT.findall(path.read_text(encoding="utf-8")):
            if value.strip("\"'") != distro.image:
                problems.append(f"{path.name}: ARG BASE_IMAGE defaults to {value}, not {distro.image} from distros.yml")
    readme = directory / "README.md"
    if readme.is_file():
        ids = "|".join(re.escape(d.id) for d in distros.items)
        named = re.findall(rf"\b({ids}) ?([0-9]+\.[0-9]+)\b", readme.read_text(encoding="utf-8"), re.I)
        for distro_id, version in sorted({(d.lower(), v) for d, v in named}):
            current = distros.get(distro_id).version
            if version != current:
                problems.append(f"README.md names {distro_id} {version}, but distros.yml builds on {current}")
    return problems


def _undeclared(text: str, passed: set[str]) -> list[tuple[str, str]]:
    """(line, name) of each build argument used where it is not set.

    An ARG counts from its line to the end of its stage and in stages built
    on that one. Before that the value is empty, and with `set -u` the build
    fails, often after a long compile. Only names the Dockerfile declares or
    the build passes are checked, so shell variables are left alone.
    """
    known = passed | set(_ARG.findall(text))
    stages: dict[str, set[str]] = {}
    current: set[str] | None = None
    out = []
    for number, line in _instructions(text):
        keyword = line.split(None, 1)[0].upper()
        if keyword == "FROM":
            match = _STAGE.match(line)
            current = set(stages.get(match[1].lower(), ())) if match else set()
            if match and match[2]:
                stages[match[2].lower()] = current
            continue
        if current is None:
            continue
        here = set(_ASSIGNED.findall(line)) if keyword == "RUN" else set()
        used = {name for name in _USE.findall(line) if name in known}
        out += [(f"line {number}", name) for name in sorted(used - current - here)]
        if keyword == "ARG":
            current.update(_ARG.findall(line))
        elif keyword == "ENV":
            current.update(re.findall(r"([A-Za-z_][A-Za-z0-9_]*)=", line))
    return out


def _instructions(text: str) -> list[tuple[int, str]]:
    """(first line number, text) of each instruction, with continuation lines joined and comments dropped."""
    out: list[tuple[int, str]] = []
    start, parts = 0, []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        start = start if parts else number
        continued = line.rstrip().endswith("\\")
        parts.append(line.rstrip()[:-1] if continued else line)
        if not continued:
            out.append((start, " ".join(parts).strip()))
            parts = []
    return out
