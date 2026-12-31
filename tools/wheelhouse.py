#!/usr/bin/env python3
"""The public linux_wasm32 wheels that pip in a Yurt sandbox installs.

    wheelhouse.py unpack --archive FILE --into DIR
    wheelhouse.py page --wheels DIR --out FILE

`unpack` checks a wheelhouse archive (a private YurtOS/yurt-pypi release)
against its own manifest, and leaves its wheels in DIR. `page` writes the page
that `pip --find-links` reads: a link to each wheel in DIR, with its sha256.
DIR is the page's neighbour: wheels/wheelhouse-3.14-M beside wheels/3.14.
"""

import argparse
import hashlib
import io
import json
import re
import subprocess
import tarfile
import urllib.parse
from pathlib import Path

# What the Python 3.14 of a sandbox can load: its own extensions, programs, pure Python.
WHEEL = re.compile(
    r"\w+-[0-9][\w.+!]*(-[0-9]\w*)?-(cp314-cp314-linux_wasm32|py3-none-linux_wasm32|py3-none-any)\.whl", re.ASCII
)
SCHEMA = 1


def unpack(archive: Path, into: Path) -> list[str]:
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


def page(wheels: Path) -> str:
    links = ""
    for wheel in sorted(wheels.glob("*.whl")):
        url = f"../{wheels.name}/{urllib.parse.quote(wheel.name)}#sha256={hashlib.sha256(wheel.read_bytes()).hexdigest()}"
        links += f'<a href="{url}">{wheel.name}</a><br>\n'
    if not links:
        raise SystemExit(f"wheelhouse: no wheel in {wheels}")
    return f"<!doctype html>\n<title>Yurt wheels</title>\n<h1>Yurt wheels, {wheels.name}</h1>\n{links}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("unpack")
    one.add_argument("--archive", type=Path, required=True)
    one.add_argument("--into", type=Path, required=True)
    two = commands.add_parser("page")
    two.add_argument("--wheels", type=Path, required=True)
    two.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "unpack":
        print(f"wheelhouse: {len(unpack(args.archive, args.into))} wheels")
    else:
        text = page(args.wheels)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text)


if __name__ == "__main__":
    main()
