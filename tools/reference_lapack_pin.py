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
- what its build reads is the same at the pin's `ports_sha` as at the commit being built:
  ports/reference-lapack, and the files it takes from yurt-sdk-libs, clang and flang (READ). If
  the tree of a compiler port differs, the archives of its releases at the two commits, from
  packages.yurtos.com with the sha256 packages/*.json gives, are compared in those files.
  LAPACK is built with the compiler ports of its own commit, not with those archives, so each
  archive must be known to be built from that commit's tree: the port may have had only one tree
  with that version and build in the history of yurt-ports main, from which all is published
  (the archives do not record their commit). Anything else, or anything that cannot be
  determined, refuses the pin.

The Yurt CLI and image that run the build are not compared: they are not in its result.

Standard library only, plus the `zstd` and `git` commands.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import io
import json
import posixpath
import re
import subprocess
import sys
import tarfile
import tempfile
import time
import tomllib
import urllib.parse
import urllib.request
from pathlib import Path
from typing import IO

PACKAGE = "reference-lapack"
PORT = f"ports/{PACKAGE}"
# What its build reads of each compiler package (yurt-ports ports/reference-lapack/scripts): a file,
# or a directory with everything in it. The build links nothing, so the SDK's libraries are not here.
READ = {
    "yurt-sdk-libs": ("usr/lib/yurt-sdk/include/",),
    "clang": ("bin/clang-23", "bin/llvm-ar", "usr/lib/clang/", "usr/share/doc/clang/LICENSE.TXT"),
    "flang": (
        "bin/flang",
        "opt/yurt-flang/bin/flang",
        "opt/yurt-flang/bin/flang-23",
        # All of it, not only clang/: up to yurt_8 Flang's modules were in another directory.
        "opt/yurt-flang/usr/lib/",
    ),
}
SITE = "https://packages.yurtos.com/"
MAX_ARCHIVE = 256 << 20
MAX_UNPACKED = 1 << 30
DOWNLOAD_SECONDS = 300
DOWNLOAD_TRIES = 3
MAIN = "refs/remotes/origin/main"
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


class Undecided(PinError):
    """The pin could not be checked, for a reason that a new LAPACK is not the answer to."""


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


def entries(repo_root: Path, package: str, version: str, build: str) -> list[dict]:
    """The packages/<package>.json entries of a release."""
    try:
        versions = json.loads((repo_root / "packages" / f"{package}.json").read_text())["versions"]
        return [e for e in versions if e["version"] == version and e["build"] == build]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise PinError(f"reading packages/{package}.json: {error}") from error


def published(repo_root: Path, package: str, version: str, build: str) -> dict:
    """The packages/<package>.json entry of a release that is published and not yanked."""
    release = f"{package} {version}-{build}"
    matches = entries(repo_root, package, version, build)
    if len(matches) != 1:
        raise PinError(f"{release} is not published (packages/{package}.json)")
    entry = matches[0]
    if entry.get("yanked") is not False:
        raise PinError(f"{release} is yanked")
    expected = f"artifacts/{package}/{version}/{package}-{version}-{build}.yurtpkg"
    if entry.get("url") != expected:
        raise PinError(f"{release}'s url is {entry.get('url')}, not {expected}")
    return entry


def check_published(repo_root: Path, pin: dict[str, str]) -> Path:
    """The pinned release is published and not yanked, with the pinned sha256; its archive path."""
    entry = published(repo_root, PACKAGE, pin["version"], pin["build"])
    if entry.get("sha256") != pin["sha256"]:
        raise PinError(
            f"{PACKAGE} {pin['version']}-{pin['build']} is published with sha256 {entry.get('sha256')}, "
            f"not the pinned {pin['sha256']}"
        )
    return repo_root / entry["url"]


def port_tree(ports: Path, commit: str, port: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(ports), "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}:{port}"],
        capture_output=True,
        text=True,
    )
    if done.returncode != 0:
        raise PinError(f"yurt-ports {commit} has no {port} (or is not in this checkout)")
    return done.stdout.strip()


def port_release(ports: Path, commit: str, package: str) -> tuple[str, str]:
    """The (version, build) that commit's ports/<package>/yurt-pack.toml names."""
    path = f"ports/{package}/yurt-pack.toml"
    done = subprocess.run(["git", "-C", str(ports), "show", f"{commit}:{path}"], capture_output=True)
    if done.returncode != 0:
        raise PinError(f"yurt-ports {commit} has no {path}")
    try:
        manifest = tomllib.loads(done.stdout.decode())
    except ValueError as error:
        raise PinError(f"reading {path} at yurt-ports {commit}: {error}") from error
    release = (manifest.get("version"), manifest.get("build"))
    if not all(isinstance(part, str) and RELEASE_PART.fullmatch(part) for part in release):
        raise PinError(f"{path} at yurt-ports {commit} names no version and build")
    return release


def git_lines(ports: Path, *args: str) -> list[str]:
    done = subprocess.run(["git", "-C", str(ports), *args], capture_output=True, text=True)
    if done.returncode != 0:
        raise PinError(f"git {args[0]} in yurt-ports: {done.stderr.strip()}")
    return done.stdout.splitlines()


def check_one_tree(ports: Path, commits: tuple[str, str], package: str, release: tuple[str, str]) -> None:
    """Refuses a release that yurt-ports has had with more than one tree of the port: which of them its
    published archive was built from is not known."""
    if git_lines(ports, "rev-parse", "--is-shallow-repository") != ["false"]:
        raise PinError("the checkout does not have the whole history of yurt-ports main")
    try:
        git_lines(ports, "rev-parse", "--verify", f"{MAIN}^{{commit}}")
    except PinError as error:
        raise PinError(f"the checkout does not have the history of yurt-ports main ({MAIN})") from error
    port, trees = f"ports/{package}", set()
    # Every commit that gave the port a tree, on merged branches too.
    for commit in git_lines(ports, "rev-list", "--full-history", MAIN, *commits, "--", port):
        has_release = git_lines(ports, "ls-tree", "-r", commit, "--", f"{port}/yurt-pack.toml")
        if has_release and port_release(ports, commit, package) == release:
            trees.add(port_tree(ports, commit, port))
    if len(trees) != 1:
        raise PinError(
            f"{package} {'-'.join(release)} names {len(trees)} trees of {port} in yurt-ports' history, so which "
            "one its published archive was built from is not known"
        )


def download(entry: dict, into: IO[bytes]) -> None:
    """Write a published archive to into, from packages.yurtos.com, with its published size and sha256."""
    url, size = SITE + urllib.parse.quote(entry["url"]), entry.get("size")
    if not isinstance(size, int) or not 0 < size <= MAX_ARCHIVE:
        raise PinError(f"{url} is published with size {size}, not 1 to {MAX_ARCHIVE} bytes")
    for attempt in range(1, DOWNLOAD_TRIES + 1):
        try:
            return download_once(url, size, entry.get("sha256"), into)
        except PinError as error:
            problem = error
        if attempt < DOWNLOAD_TRIES:
            time.sleep(5 * attempt)
    raise Undecided(
        f"a published archive could not be downloaded in {DOWNLOAD_TRIES} tries: {problem}. This says nothing "
        "about the pin. Run this again"
    )


def download_once(url: str, size: int, sha256: str | None, into: IO[bytes]) -> None:
    into.seek(0)
    into.truncate()
    digest, got, deadline = hashlib.sha256(), 0, time.monotonic() + DOWNLOAD_SECONDS
    # The site refuses Python's own User-Agent.
    request = urllib.request.Request(url, headers={"User-Agent": "yurt-packages"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            if response.geturl() != url:
                raise PinError(f"{url} is redirected to {response.geturl()}")
            while got <= size and (block := response.read1(1 << 20)):
                if time.monotonic() > deadline:
                    raise PinError(f"{url} took longer than {DOWNLOAD_SECONDS} seconds")
                got += len(block)
                digest.update(block)
                into.write(block)
    except (OSError, http.client.HTTPException) as error:
        raise PinError(f"fetching {url}: {error}") from error
    if got != size:
        raise PinError(f"{url} is not the published {size} bytes")
    if digest.hexdigest() != sha256:
        raise PinError(f"{url} has sha256 {digest.hexdigest()}, not the published {sha256}")
    into.seek(0)


def decompress(archive: IO[bytes], into: IO[bytes]) -> None:
    """Write what the zstd archive holds to into, up to MAX_UNPACKED bytes."""
    left = MAX_UNPACKED
    with subprocess.Popen(["zstd", "-dcq"], stdin=archive, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as zstd:
        while block := zstd.stdout.read(1 << 20):
            left -= len(block)
            if left < 0:
                zstd.kill()
                raise PinError(f"unpacks to more than {MAX_UNPACKED} bytes")
            into.write(block)
    if zstd.returncode != 0:
        raise PinError("does not decompress")
    into.seek(0)


def is_read(package: str, name: str) -> bool:
    return any(name.startswith(path) if path.endswith("/") else name == path for path in READ[package])


def files_read(package: str, archive: IO[bytes]) -> dict[str, tuple[str, str]]:
    """What the build reads of a package's archive: name -> (type, link target or sha256). No file is unpacked."""
    files: dict[str, tuple[str, str]] = {}
    with tempfile.TemporaryFile() as plain:
        decompress(archive, plain)
        with tarfile.open(fileobj=plain, mode="r:") as tar:
            for member in tar:
                name = member.name
                if name != posixpath.normpath(name) or name.startswith(("/", "..")) or name in files:
                    raise PinError(f"unexpected name {name!r}")
                if member.isdir() or not is_read(package, name):
                    continue
                if member.isfile():
                    files[name] = ("file", hashlib.file_digest(tar.extractfile(member), "sha256").hexdigest())
                elif member.issym():
                    target = posixpath.normpath(posixpath.join(posixpath.dirname(name), member.linkname))
                    if not is_read(package, target):
                        raise PinError(f"{name} links to {member.linkname}, outside what is compared")
                    files[name] = ("symlink", member.linkname)
                else:
                    raise PinError(f"{name} is not a file or a symbolic link")
            # tarfile takes a damaged header for the end; the end is two or more blocks of zeros.
            plain.seek(tar.offset)
        rest = plain.read()
        if len(rest) < 2 * tarfile.BLOCKSIZE or rest.strip(b"\0"):
            raise PinError("ends early or is damaged: files may be missing from it")
    for path in READ[package]:
        if not any(name.startswith(path) if path.endswith("/") else name == path for name in files):
            raise PinError(f"has no {path}")
    return files


def published_files(repo_root: Path, package: str, release: tuple[str, str]) -> dict[str, tuple[str, str]]:
    entry = published(repo_root, package, *release)
    with tempfile.TemporaryFile() as archive:
        download(entry, archive)
        try:
            return files_read(package, archive)
        except (PinError, OSError, tarfile.TarError) as error:
            raise PinError(f"{posixpath.basename(entry['url'])}: {error}") from error


def compare_releases(repo_root: Path, package: str, old: tuple[str, str], new: tuple[str, str]) -> str:
    """Refuses two published releases that differ in a file the build reads."""
    published(repo_root, package, *old)  # both before any download
    if not entries(repo_root, package, *new):
        raise Undecided(
            f"{package} {'-'.join(new)} is not published (packages/{package}.json). Publish {package} first; whether "
            f"the pinned {PACKAGE} is stale can be told only then"
        )
    published(repo_root, package, *new)
    was, now = (published_files(repo_root, package, release) for release in (old, new))
    names = f"{package} {'-'.join(old)} and {'-'.join(new)}"
    differ = sorted(name for name in was.keys() | now.keys() if was.get(name) != now.get(name))
    if differ:
        more = f" and {len(differ) - 5} more" if len(differ) > 5 else ""
        raise PinError(f"{names} differ in what its build reads: {', '.join(differ[:5])}{more}")
    return f"{names} have the same {len(now)} files its build reads"


def check_inputs(repo_root: Path, ports: Path, built: str, head: str) -> list[str]:
    """Refuses unless the build reads the same at both yurt-ports commits; what was compared."""
    if port_tree(ports, built, PORT) != port_tree(ports, head, PORT):
        raise PinError(f"{PORT} changed")
    moved = {}
    for package in READ:
        port = f"ports/{package}"
        if port_tree(ports, built, port) != port_tree(ports, head, port):
            old, new = (port_release(ports, commit, package) for commit in (built, head))
            for release in (old, new):
                check_one_tree(ports, (built, head), package, release)
            moved[package] = (old, new)
    return [compare_releases(repo_root, package, old, new) for package, (old, new) in moved.items()]


def check_unchanged(repo_root: Path, ports: Path, pin: dict[str, str]) -> str:
    """The pinned release is what a build from the checkout's HEAD would give; says why."""
    head = subprocess.run(
        ["git", "-C", str(ports), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
    ).stdout.strip()
    try:
        compared = check_inputs(repo_root, ports, pin["ports_sha"], head)
    except Undecided:
        raise
    except PinError as error:
        raise PinError(
            f"{error}. The pinned {PACKAGE} {pin['version']}-{pin['build']} was built from yurt-ports "
            f"{pin['ports_sha']} and this run builds {head}: the pinned release is stale, or cannot be shown "
            f"not to be. Publish {PACKAGE} from {head} and pin it in {PIN}."
        ) from error
    return "; ".join([f"at {head} {PORT} is unchanged", *(compared or ["so are its compiler ports"])])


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
    unchanged = check_unchanged(repo_root, ports, pin)
    unpack(archive, pin, dest)
    return (
        f"staged {PACKAGE} {pin['version']}-{pin['build']} (sha256 {pin['sha256']}, built from yurt-ports "
        f"{pin['ports_sha']}; {unchanged}) in {dest}"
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
