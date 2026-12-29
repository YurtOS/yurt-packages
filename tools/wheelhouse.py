#!/usr/bin/env python3
"""The public folder of linux_wasm32 wheels that pip in a Yurt sandbox reads.

    wheelhouse.py unpack --archive FILE --tag wheelhouse-yurt_N-M --into DIR
    wheelhouse.py index --releases releases.json --into DIR

`unpack` checks a wheelhouse archive (a private YurtOS/yurt-pypi release)
against its own manifest and the release tag, and leaves its wheels in DIR.
`index` writes, for each yurt_N that has a release of that tag here,
DIR/yurt_N/index.html: links to the wheels of the newest M, with their
sha256, in the form `pip --find-links` reads. DIR/3.14 is the same page for the
newest of those builds, and so is the page of each build in SAME_WHEELS.
"""

import argparse
import hashlib
import html
import io
import json
import re
import subprocess
import tarfile
import urllib.parse
from pathlib import Path

TAG = re.compile(r"wheelhouse-(yurt_[0-9]+)-([1-9][0-9]*)")
WHEEL = re.compile(r"\w+-[0-9][\w.+!]*(-[0-9]\w*)?-[a-z0-9_.]+-[a-z0-9_.]+-(linux_wasm32|any)\.whl", re.ASCII)
DIGEST = re.compile(r"sha256:([0-9a-f]{64})")
SCHEMA = 1
PYTHON = "3.14"
# Builds of the python package that take the wheels of an earlier build: the
# earlier wheels were installed and used on them, so none was built again.
# A release of the build's own replaces its entry.
SAME_WHEELS = {"yurt_12": "yurt_11"}


def unpack(archive: Path, tag: str, into: Path) -> list[str]:
    match = TAG.fullmatch(tag)
    if not match:
        raise SystemExit(f"wheelhouse: {tag!r} is not wheelhouse-yurt_N-M")
    plain = subprocess.run(["zstd", "-dc", str(archive)], check=True, capture_output=True).stdout
    files = {}
    with tarfile.open(fileobj=io.BytesIO(plain)) as tar:
        for member in tar:
            if not member.isfile() or member.name in files:
                raise SystemExit(f"wheelhouse: unexpected member {member.name!r}")
            files[member.name] = tar.extractfile(member).read()
    manifest = json.loads(files.pop("MANIFEST.json", b"null"))
    if not isinstance(manifest, dict) or manifest.get("schema") != SCHEMA:
        raise SystemExit(f"wheelhouse: no manifest of schema {SCHEMA}")
    if manifest.get("python_build") != match[1]:
        raise SystemExit(f"wheelhouse: {tag} is built for python {manifest.get('python_build')}")
    listed = {wheel["file"]: wheel["sha256"] for wheel in manifest["wheels"]}
    if not listed or len(listed) != len(manifest["wheels"]) or set(listed) != set(files):
        raise SystemExit(f"wheelhouse: manifest and archive differ: {sorted(set(listed) ^ set(files))}")
    for name, data in files.items():
        if not WHEEL.fullmatch(name):
            raise SystemExit(f"wheelhouse: {name!r} is not a wheel for Yurt")
        if hashlib.sha256(data).hexdigest() != listed[name]:
            raise SystemExit(f"wheelhouse: {name}: sha256 does not match the manifest")
    into.mkdir(parents=True)
    for name, data in files.items():
        (into / name).write_bytes(data)
    return sorted(files)


def page(title: str, links: list[tuple[str, str]]) -> str:
    rows = "".join(f'<a href="{html.escape(url)}">{html.escape(text)}</a><br>\n' for url, text in links)
    title = html.escape(title)
    return f"<!doctype html>\n<title>{title}</title>\n<h1>{title}</h1>\n{rows}"


def index(releases: list[dict], into: Path) -> list[str]:
    newest: dict[str, tuple[int, dict]] = {}
    for release in releases:
        match = TAG.fullmatch(release["tag_name"])
        if not match or release["draft"]:
            continue
        build, number = match[1], int(match[2])
        if build not in newest or number > newest[build][0]:
            newest[build] = (number, release)
    builds = sorted(newest, key=lambda build: int(build.removeprefix("yurt_")))
    pages: list[str] = []
    for build in builds:
        release = newest[build][1]
        links = []
        for asset in sorted(release["assets"], key=lambda asset: asset["name"]):
            if not asset["name"].endswith(".whl"):
                continue
            digest = DIGEST.fullmatch(asset.get("digest") or "")
            if not digest:
                raise SystemExit(f"wheelhouse: {release['tag_name']}: {asset['name']} has no sha256")
            links.append((f"{asset['browser_download_url']}#sha256={digest[1]}", asset["name"]))
        if not links:
            raise SystemExit(f"wheelhouse: {release['tag_name']} has no wheel")
        folders = [build, *(new for new, old in SAME_WHEELS.items() if old == build and new not in newest)]
        if build == builds[-1]:
            folders.append(PYTHON)
        for folder in folders:
            (into / folder).mkdir(parents=True)
            (into / folder / "index.html").write_text(page(f"Yurt wheels for python {folder}", links))
            pages.append(folder)
    into.mkdir(parents=True, exist_ok=True)
    top = [(f"{urllib.parse.quote(folder)}/", folder) for folder in pages]
    (into / "index.html").write_text(page("Yurt wheels, by build of the python package", top))
    return pages


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("unpack")
    one.add_argument("--archive", type=Path, required=True)
    one.add_argument("--tag", required=True)
    one.add_argument("--into", type=Path, required=True)
    two = commands.add_parser("index")
    two.add_argument("--releases", type=Path, required=True)
    two.add_argument("--into", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "unpack":
        names = unpack(args.archive, args.tag, args.into)
        print(f"wheelhouse: {len(names)} wheels of {args.tag}")
    else:
        builds = index(json.loads(args.releases.read_text()), args.into)
        print(f"wheelhouse: an index for {', '.join(builds) or 'no python build'}")


if __name__ == "__main__":
    main()
