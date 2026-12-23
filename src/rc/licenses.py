"""License files a package repository keeps for wheels that leave them out.

They are in licenses/<name>-<version>/, written by the repository's
scripts/bundled-licenses.py, and the build fails when requirements.lock
pins another version. When a new lock moves such a wheel, licenses.yml
runs the script and commits its result with the lock, but only when
nothing about the licenses changed besides versions:

- the new wheels carry license files of the same names as the old ones and
  declare the same license;
- the script succeeds and writes the same files as before, each with the
  same bytes, apart from versions in the names of their directories;
- SOURCES, which lists where the files came from, differs only in versions,
  checksums and the patches a wheel's own source release applies. License
  identifiers such as LGPL-2.1-or-later and the rest of each URL count.

Anything else is left to a person, who reads the new texts.
"""

import email.parser
import email.policy
import hashlib
import io
import json
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path

from rc import http, locks
from rc.errors import RcError, http_error

DIRECTORY = "licenses"
SCRIPT = "scripts/bundled-licenses.py"
SOURCES = "SOURCES"
SIMPLE_JSON = "application/vnd.pypi.simple.v1+json"
SIMPLE = "https://pypi.org/simple/{}/"
FILES_HOST = "https://files.pythonhosted.org/"
# The names scripts/metadata.py of the Python packages copies from a wheel.
LICENSE_NAMES = ("LICENSE", "LICENCE", "COPYING", "NOTICE", "AUTHORS")
MAX_FILES = 2000
MAX_BYTES = 20_000_000
MAX_WHEEL = 100_000_000
MAX_WHEEL_ENTRY = 5_000_000

_PATH = re.compile(r"licenses/[A-Za-z0-9][A-Za-z0-9._-]*-[0-9][A-Za-z0-9.]*/(?:[A-Za-z0-9._-]+/)*[A-Za-z0-9._-]+")
# files.pythonhosted.org puts a file below a hash of its content.
_PYPI_FILE = re.compile(r"(?<=https://files\.pythonhosted\.org/packages/)[0-9a-f]{2}/[0-9a-f]{2}/[0-9a-f]{60}(?=/)")
_DIGEST = re.compile(r"\b(?:[0-9a-f]{64}|[0-9a-f]{40})\b")
_RUSTC = re.compile(r"\([0-9a-f]{9} [0-9]{4}-[0-9]{2}-[0-9]{2}\)")
_PATCH = re.compile(r"^ +patched with [A-Za-z0-9._-]+\.patch from the [A-Za-z0-9._-]+ source release$", re.M)
_LICENSE_ID = re.compile(r"\b(?:[AL]?GPL|GFDL|MPL|Apache|BSL|Unicode|EPL|CDDL|OFL|AFL|CC-[A-Z-]+|PSF|Python|Artistic|OLDAP|ZPL)-[0-9.]+")
_DIRECTORY_VERSION = re.compile(r"-[0-9]+(?:\.[0-9]+)*(?:[a-z+.-][A-Za-z0-9+.-]*)?$")
_VERSION = re.compile(r"(?<![A-Za-z0-9.])v?[0-9]+(?:\.[0-9]+)+(?:(?:a|b|rc|\.post)[0-9]+)?(?![A-Za-z0-9])")


@dataclass(frozen=True)
class Move:
    """A wheel with a directory in licenses/ that a lock pins at another version."""

    name: str
    old: str
    new: tuple[str, ...]

    def __str__(self) -> str:
        return f"{self.name} {self.old} to {' and '.join(self.new) or 'nothing (no longer locked)'}"


def is_path(path: str) -> bool:
    """Whether path is a file of a directory licenses/<name>-<version>/."""
    return bool(_PATH.fullmatch(path)) and not any(part in (".", "..") for part in path.split("/"))


def moves(paths, lock: bytes) -> list[Move]:
    """The directories among repository paths whose version is not the one in the lock."""
    directories = {path.split("/")[1] for path in paths if path.startswith(f"{DIRECTORY}/") and path.count("/") >= 2}
    pinned = locks.pins(lock)
    out = []
    for directory in sorted(directories):
        name, _, version = directory.rpartition("-")
        if not name:
            continue
        new = pinned.get(locks.normalize(name), set())
        if new != {version}:
            out.append(Move(name, version, tuple(sorted(new))))
    return out


def read_tree(root: Path) -> dict[str, bytes]:
    """The files of root/licenses, by their path in the repository."""
    base = root / DIRECTORY
    out: dict[str, bytes] = {}
    size = 0
    if base.is_symlink() or not base.is_dir():
        raise RcError(f"{base} is not a directory")
    for directory, subdirectories, files in base.walk(follow_symlinks=False):
        for name in sorted(subdirectories + files):
            path = directory / name
            if path.is_symlink() or not (path.is_dir() or path.is_file()):
                raise RcError(f"{path} is neither a file nor a directory")
        for name in files:
            path = directory / name
            size += path.stat().st_size
            if len(out) >= MAX_FILES or size > MAX_BYTES:
                raise RcError(f"{base} has more than {MAX_FILES} files or {MAX_BYTES} bytes")
            out[path.relative_to(root).as_posix()] = path.read_bytes()
    return out


def _by_name(files: dict[str, bytes]) -> dict[str, list[str]]:
    """The paths by what is left of them without versions.

    licenses/rpds-py-2026.9.1/bundled/libc-0.2.177/LICENSE-MIT is under
    licenses/rpds-py/bundled/libc/LICENSE-MIT, with that file of any other
    version of the crate.
    """
    out: dict[str, list[str]] = {}
    for path in sorted(files):
        *directories, name = path.split("/")
        out.setdefault("/".join([_DIRECTORY_VERSION.sub("", d) for d in directories] + [name]), []).append(path)
    return out


def _wording(sources: bytes) -> list[str]:
    """The words of a SOURCES file without versions, checksums and patches."""
    text = _PATCH.sub("", sources.decode("utf-8", "replace"))
    text = _LICENSE_ID.sub(lambda m: m.group().replace(".", "_"), text)
    for pattern in (_PYPI_FILE, _DIGEST, _RUSTC, _VERSION):
        text = pattern.sub("#", text)
    return text.split()


def compare(old: dict[str, bytes], new: dict[str, bytes], lock: bytes) -> list[str]:
    """Why the files the script wrote need a person to read them; empty when only versions moved."""
    problems = [f"{SCRIPT} wrote no directory for {m.name} {' and '.join(m.new)}" for m in moves(new, lock)]
    before, after = _by_name(old), _by_name(new)
    for key in sorted(set(before) | set(after)):
        was, now = before.get(key, []), after.get(key, [])
        problems += [f"{path} has no new version" for path in was[len(now) :]]
        problems += [f"{path} is new" for path in now[len(was) :]]
        for past, path in zip(was, now, strict=False):
            if new[path] == old[past]:
                continue
            if path.rpartition("/")[2] != SOURCES:
                problems.append(f"{path} has another text than {past}")
            elif _wording(new[path]) != _wording(old[past]):
                problems.append(f"{path} differs from {past} in more than versions and checksums")
    return problems


def changes(old: dict[str, bytes], new: dict[str, bytes]) -> dict[str, bytes | None]:
    """The files to write, and None for each file to delete."""
    out: dict[str, bytes | None] = {path: content for path, content in new.items() if old.get(path) != content}
    out.update({path: None for path in old if path not in new})
    return out


# wheels


def _installable(filename: str, python: str) -> bool:
    """Whether the images may install this wheel: Linux on amd64 or arm64, for the Python the lock is made for."""
    parts = filename.removesuffix(".whl").split("-")
    if not filename.endswith(".whl") or len(parts) < 5:
        return False
    tag, abi, platform = parts[-3:]
    if platform != "any" and not (
        platform.startswith(("manylinux", "musllinux", "linux")) and platform.endswith(("x86_64", "aarch64"))
    ):
        return False
    minor = int(python.partition(".")[2])
    if abi == "abi3":
        return any(re.fullmatch(r"cp3[0-9]+", t) and int(t[3:]) <= minor for t in tag.split("."))
    return f"cp3{minor}" in tag.split(".") and abi in (f"cp3{minor}", "none") or "py3" in tag.split(".")


def _declared(wheel: bytes, name: str) -> tuple:
    """The names of a wheel's license files and the license its metadata declares."""
    try:
        archive = zipfile.ZipFile(io.BytesIO(wheel))
        entries = [i for i in archive.infolist() if i.filename.partition("/")[0].endswith(".dist-info") and not i.is_dir()]
        metadata = [i for i in entries if i.filename.count("/") == 1 and i.filename.endswith("/METADATA")]
        if len(metadata) != 1 or metadata[0].file_size > MAX_WHEEL_ENTRY:
            raise RcError(f"{name}: unexpected METADATA")
        text = archive.read(metadata[0]).decode("utf-8", "replace")
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, ValueError) as exc:
        raise RcError(f"{name}: unreadable wheel: {exc}") from None
    files = set()
    for entry in entries:
        _, *rest = entry.filename.split("/")
        if rest[0] == "licenses" or rest[-1].upper().startswith(LICENSE_NAMES):
            files.add("/".join(rest))
    headers = email.parser.Parser(policy=email.policy.compat32).parsestr(text, headersonly=True)
    terms = {" ".join(str(headers.get(key) or "").split()) for key in ("License", "License-Expression")}
    classifiers = {c for c in headers.get_all("Classifier", []) if str(c).startswith("License ::")}
    return tuple(sorted(files)), tuple(sorted(terms - {""})), tuple(sorted(classifiers))


def _wheels(web: http.Transport, name: str, version: str, lock: bytes, python: str) -> set[tuple]:
    """What each wheel of one version that the images may install declares about its license."""
    url = SIMPLE.format(locks.normalize(name))
    resp = http.follow(web, "GET", url, {"Accept": SIMPLE_JSON})
    if resp.status != 200:
        raise http_error(f"PyPI, {name}", resp.status)
    try:
        files = json.loads(resp.body)["files"]
    except (ValueError, KeyError, TypeError):
        raise RcError(f"PyPI: unreadable index for {name}") from None
    locked = locks.hashes(lock).get((locks.normalize(name), version), set())
    out = set()
    for entry in files:
        filename, address = str(entry.get("filename")), str(entry.get("url"))
        sha256 = str((entry.get("hashes") or {}).get("sha256"))
        if sha256 not in locked or not _installable(filename, python):
            continue
        if not address.startswith(FILES_HOST):
            raise RcError(f"{filename} is not at {FILES_HOST}")
        wheel = http.get(web, address)
        if hashlib.sha256(wheel).hexdigest() != sha256:
            raise RcError(f"{filename} does not match its sha256 in the lock")
        out.add(_declared(wheel, filename))
    if not out:
        raise RcError(f"no wheel of {name} {version} in the lock is for the images")
    return out


def check_wheels(web: http.Transport, moved: list[Move], old: bytes, new: bytes, python: str) -> list[str]:
    """Why the moved wheels need a person to read their licenses; empty when they declare what they did before."""
    problems = []
    for move in moved:
        if len(move.new) != 1:
            problems.append(f"the lock moves {move}")
            continue
        before = _wheels(web, move.name, move.old, old, python)
        after = _wheels(web, move.name, move.new[0], new, python)
        for index, what in enumerate(("other license files", "another License field", "other license classifiers")):
            if {w[index] for w in before} != {w[index] for w in after}:
                problems.append(f"the wheels of {move.name} {move.new[0]} have {what} than those of {move.old}")
    return problems
