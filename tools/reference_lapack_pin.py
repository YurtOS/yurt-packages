#!/usr/bin/env python3
"""Stage the pinned, published Reference LAPACK for the Python set's build.

Reference LAPACK takes most of a Python-set build, and its port rarely changes, so the set does
not rebuild it: it links the reference-lapack release this repository published, the one
pins/reference-lapack.json names. `stage` unpacks that release into the yurt-ports checkout as
the port's build/stage (where ports/numpy reads it) after three checks, each of which fails the
run rather than build or skip anything:

- the pin names a published, not yanked reference-lapack release with the pinned sha256
  (packages/reference-lapack.json);
- the archive in artifacts/ has the pinned sha256 (it is hashed, then unpacked from the same
  bytes), records the pin's `ports_sha` as the yurt-ports commit it was built from (the publish
  writes it to PROVENANCE), and holds the archives and CBLAS headers numpy links;
- ports/reference-lapack, the compiler ports its build uses (ports/yurt-sdk-libs, ports/clang,
  ports/flang) and the Yurt CLI and image pins it builds in (.github/ci-pins.env) are the same at
  the pin's `ports_sha` as at the commit being built. When one changed, the pinned release is stale:
  publish reference-lapack from the new commit, then pin it.

Standard library only, plus the `zstd` and `git` commands.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import subprocess
import sys
import tarfile
from pathlib import Path

PACKAGE = "reference-lapack"
PORT = f"ports/{PACKAGE}"
# The ports the release is built from: its own and the compilers its build stages
# (ports/yurt-sdk-libs, ports/clang, ports/flang; yurt-ports scripts/lib/port-graph.sh's port_dependencies).
BUILT_FROM = (PORT, "ports/yurt-sdk-libs", "ports/clang", "ports/flang")
# The Yurt CLI and image the build runs in: the lines of yurt-ports' ci-pins.env that
# publish-package.yml's LAPACK build environment step reads (YURT_CLI_*, IMAGE_*).
CI_PINS = ".github/ci-pins.env"
CI_PIN_LINE = re.compile(r"(?:YURT_CLI|IMAGE)_[A-Z0-9_]*=.*")
# Written by publish-package.yml's package step: the yurt-ports commit the release was built from.
PROVENANCE = f"usr/share/doc/{PACKAGE}/yurt-ports-commit"
# What ports/numpy's build.sh requires of the stage (non-empty).
REQUIRED = tuple(
    [f"usr/lib/{name}" for name in ("liblapack.a", "libcblas.a", "libblas.a", "libflang_rt.runtime.a")]
    + ["usr/include/cblas.h", "usr/include/cblas_mangling.h"]
)
PIN = Path("pins") / f"{PACKAGE}.json"
PIN_KEYS = {"version", "build", "sha256", "ports_sha"}
RELEASE_PART = re.compile(r"[A-Za-z0-9._+~-]+")
SHA256 = re.compile(r"[0-9a-f]{64}")
COMMIT = re.compile(r"[0-9a-f]{40}")


class PinError(Exception):
    pass


def read_pin(repo_root: Path) -> dict[str, str]:
    path = repo_root / PIN
    try:
        pin = json.loads(path.read_text())
    except (OSError, ValueError) as error:
        raise PinError(f"reading {PIN}: {error}") from error
    if not isinstance(pin, dict) or set(pin) != PIN_KEYS or not all(isinstance(v, str) for v in pin.values()):
        raise PinError(f"{PIN} must hold exactly the strings {', '.join(sorted(PIN_KEYS))}")
    for key in ("version", "build"):
        if not RELEASE_PART.fullmatch(pin[key]):
            raise PinError(f"{PIN}: unexpected {key} {pin[key]!r}")
    if not SHA256.fullmatch(pin["sha256"]):
        raise PinError(f"{PIN}: sha256 must be 64 lowercase hex digits")
    if not COMMIT.fullmatch(pin["ports_sha"]):
        raise PinError(f"{PIN}: ports_sha must be a full 40-hex yurt-ports commit")
    return pin


def check_published(repo_root: Path, pin: dict[str, str]) -> Path:
    """The pinned release is published and not yanked, with the pinned sha256; its archive path."""
    release = f"{PACKAGE} {pin['version']}-{pin['build']}"
    try:
        entries = json.loads((repo_root / "packages" / f"{PACKAGE}.json").read_text())["versions"]
        matches = [e for e in entries if e["version"] == pin["version"] and e["build"] == pin["build"]]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise PinError(f"reading packages/{PACKAGE}.json: {error}") from error
    if len(matches) != 1:
        raise PinError(f"{release} is not published (packages/{PACKAGE}.json)")
    entry = matches[0]
    if entry.get("yanked") is not False:
        raise PinError(f"{release} is yanked")
    if entry.get("sha256") != pin["sha256"]:
        raise PinError(f"{release} is published with sha256 {entry.get('sha256')}, not the pinned {pin['sha256']}")
    name = f"{PACKAGE}-{pin['version']}-{pin['build']}.yurtpkg"
    expected = f"artifacts/{PACKAGE}/{pin['version']}/{name}"
    if entry.get("url") != expected:
        raise PinError(f"{release}'s url is {entry.get('url')}, not {expected}")
    return repo_root / expected


def port_tree(ports: Path, commit: str, port: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(ports), "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}:{port}"],
        capture_output=True,
        text=True,
    )
    if done.returncode != 0:
        raise PinError(f"yurt-ports {commit} has no {port} (or is not in this checkout)")
    return done.stdout.strip()


def ci_pins(ports: Path, commit: str) -> list[str]:
    done = subprocess.run(
        ["git", "-C", str(ports), "show", f"{commit}:{CI_PINS}"], capture_output=True, text=True
    )
    if done.returncode != 0:
        raise PinError(f"yurt-ports {commit} has no {CI_PINS} (or is not in this checkout)")
    lines = [line for line in done.stdout.splitlines() if CI_PIN_LINE.fullmatch(line)]
    if not lines:
        raise PinError(f"yurt-ports {commit}'s {CI_PINS} has no YURT_CLI_* or IMAGE_* pins")
    return lines


def build_inputs(ports: Path, commit: str) -> dict[str, object]:
    """What the release's build reads from yurt-ports at commit: the BUILT_FROM trees and Yurt pins."""
    inputs: dict[str, object] = {port: port_tree(ports, commit, port) for port in BUILT_FROM}
    inputs[f"the Yurt CLI and image pins in {CI_PINS}"] = ci_pins(ports, commit)
    return inputs


def check_port_unchanged(ports: Path, pin: dict[str, str]) -> str:
    """The checkout's HEAD has the port trees and Yurt pins the pinned release was built from."""
    head = subprocess.run(
        ["git", "-C", str(ports), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    built, now = build_inputs(ports, pin["ports_sha"]), build_inputs(ports, head)
    for what in built:
        if built[what] != now[what]:
            raise PinError(
                f"{what} changed between yurt-ports {pin['ports_sha']}, which the pinned {PACKAGE} "
                f"{pin['version']}-{pin['build']} was built from, and {head}, which this run builds: "
                f"the pinned release is stale. Publish {PACKAGE} from {head} and pin it in {PIN}."
            )
    return head


def recorded_commit(tar: tarfile.TarFile, name: str) -> str:
    try:
        member = tar.getmember(PROVENANCE)
    except KeyError:
        member = None
    reader = tar.extractfile(member) if member is not None and member.isfile() else None
    if reader is None:
        raise PinError(f"{name} records no yurt-ports commit ({PROVENANCE})")
    return reader.read().decode(errors="replace").strip()


def unpack(archive: Path, pin: dict[str, str], dest: Path) -> None:
    """Unpack the archive's files (not its info/ metadata) into dest, from the hashed bytes."""
    sha256 = pin["sha256"]
    try:
        data = archive.read_bytes()
    except OSError as error:
        raise PinError(f"reading {archive}: {error}") from error
    actual = hashlib.sha256(data).hexdigest()
    if actual != sha256:
        raise PinError(f"{archive.name} has sha256 {actual}, not the pinned {sha256}")
    if dest.exists():
        raise PinError(f"{dest} already exists; the pinned release is unpacked into a fresh checkout only")
    done = subprocess.run(["zstd", "-dcq"], input=data, capture_output=True)
    if done.returncode != 0:
        raise PinError(f"{archive.name} does not decompress: {done.stderr.decode(errors='replace').strip()}")
    with tarfile.open(fileobj=io.BytesIO(done.stdout)) as tar:
        members = [m for m in tar.getmembers() if m.name.split("/", 1)[0] != "info"]
        recorded = recorded_commit(tar, archive.name)
        if recorded != pin["ports_sha"]:
            raise PinError(
                f"{archive.name} was built from yurt-ports {recorded}, not the pinned ports_sha {pin['ports_sha']}"
            )
        files = {m.name for m in members if m.isfile() and m.size > 0}
        missing = [name for name in REQUIRED if name not in files]
        if missing:
            raise PinError(f"{archive.name} lacks what numpy links: {', '.join(missing)}")
        dest.mkdir(parents=True)
        tar.extractall(dest, members=members, filter="data")


def stage(repo_root: Path, ports: Path, dest: Path) -> str:
    pin = read_pin(repo_root)
    archive = check_published(repo_root, pin)
    head = check_port_unchanged(ports, pin)
    unpack(archive, pin, dest)
    return (
        f"staged {PACKAGE} {pin['version']}-{pin['build']} (sha256 {pin['sha256']}, built from yurt-ports "
        f"{pin['ports_sha']}; {', '.join(BUILT_FROM)} and the Yurt pins in {CI_PINS} are unchanged at {head}) "
        f"in {dest}"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    stage_parser = sub.add_parser("stage", help="check the pin and unpack the pinned release")
    stage_parser.add_argument("--repo-root", type=Path, required=True, help="the yurt-packages checkout")
    stage_parser.add_argument("--ports", type=Path, required=True, help="the yurt-ports checkout being built")
    stage_parser.add_argument("--dest", type=Path, required=True, help="the directory to create and unpack into")
    args = parser.parse_args(argv)
    try:
        message = stage(args.repo_root, args.ports, args.dest)
    except PinError as error:
        print(f"::error::{error}")
        return 1
    print(message)
    return 0


if __name__ == "__main__":
    sys.exit(main())
