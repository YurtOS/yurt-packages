#!/usr/bin/env python3
"""Publish Package's build numbers: a recipe has none, the publish run sets it.

Every yurt-pack.toml in yurt-ports says `build = "local"`, which is what a local build is named. A
publish run works on yurt_N:

- `next` (the plan) prints "name/version/yurt_N ..." for the run's packages: N is one more than the
  highest build of that version in packages/<name>.json, yanked ones included, as pkg ranks them (a
  build of another form counts as 0); yurt_0 when the version has none. The Python set shares one
  number, the highest of its seven.
- `write` puts the plan's numbers in the recipes of a job's yurt-ports checkout, so that whatever
  reads the recipe there sees them. It refuses a recipe that is not `local`.
- `record`, after yurt-repo-ci has written packages/<name>.json, adds the yurt-ports commit of the
  run to the new entry as `ports_commit`. yurt-repo-ci drops the fields that it does not know, so the
  commits of the older entries are put back from HEAD.

Standard library only: the workflow runs it with the runner's python3.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

from publish_policy import build_rank
from publish_units import PYTHON_SET

LOCAL = "local"
VERSION = re.compile(r"[A-Za-z0-9._+~-]+")
RELEASE = re.compile(r"([a-z0-9][a-z0-9-]*)/([A-Za-z0-9._+~-]+)/(yurt_(?:0|[1-9][0-9]*))")
# The recipe's own build, before its first table.
BUILD_LINE = re.compile(rf'^build[ \t]*=[ \t]*"{LOCAL}"', re.MULTILINE)
COMMIT = re.compile(r"[0-9a-f]{40}")


class NumberError(Exception):
    pass


def recipe_path(ports: Path, port: str) -> Path:
    return ports / "ports" / port / "yurt-pack.toml"


def recipe_version(ports: Path, port: str) -> str:
    """The version of the port's recipe, which must name the port and no build number."""
    path = recipe_path(ports, port)
    try:
        recipe = tomllib.loads(path.read_text())
    except (OSError, ValueError) as error:
        raise NumberError(f"reading {path}: {error}") from error
    if recipe.get("name") != port:
        raise NumberError(f"{path} names {recipe.get('name')}, not {port}")
    if recipe.get("build") != LOCAL:
        raise NumberError(
            f'{path} must say build = "{LOCAL}", not {recipe.get("build")!r}: the publish run sets the number '
            "(a yurt-ports commit from before that cannot be published)"
        )
    version = recipe.get("version")
    if not isinstance(version, str) or not VERSION.fullmatch(version):
        raise NumberError(f"{path}: unexpected version {version!r}")
    return version


def next_number(repo_root: Path, name: str, version: str) -> int:
    path = repo_root / "packages" / f"{name}.json"
    if not path.exists():
        return 0
    try:
        builds = [str(e["build"]) for e in json.loads(path.read_text())["versions"] if e["version"] == version]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise NumberError(f"reading packages/{name}.json: {type(error).__name__}: {error}") from error
    return max(map(build_rank, builds), default=-1) + 1


def plan(repo_root: Path, ports: Path, packages: list[str]) -> str:
    versions = {name: recipe_version(ports, name) for name in packages}
    numbers = {name: next_number(repo_root, name, version) for name, version in versions.items()}
    if set(packages) == set(PYTHON_SET):
        numbers = dict.fromkeys(packages, max(numbers.values()))
    return " ".join(f"{name}/{versions[name]}/yurt_{numbers[name]}" for name in packages)


def parse(releases: str) -> list[tuple[str, str, str]]:
    """The (name, version, build) of each release that `plan` printed."""
    found = []
    for release in releases.split():
        match = RELEASE.fullmatch(release)
        if not match:
            raise NumberError(f"unexpected release {release!r} in the plan")
        found.append(match.groups())
    return found


def release_of(releases: str, port: str, recipe_version: str) -> str:
    """The build that the plan gives the port, whose recipe has this version."""
    found = [(version, build) for name, version, build in parse(releases) if name == port]
    if len(found) != 1:
        raise NumberError(f"the plan has no single release of {port}")
    version, build = found[0]
    if recipe_version != version:
        raise NumberError(f"the recipe of {port} has version {recipe_version}, the plan {version}")
    return build


def write(ports: Path, releases: str, packages: list[str]) -> None:
    texts = {}
    for port in packages:
        path = recipe_path(ports, port)
        build = release_of(releases, port, recipe_version(ports, port))
        before = path.read_text()
        after = BUILD_LINE.sub(f'build = "{build}"', before, count=1)
        if tomllib.loads(after) != {**tomllib.loads(before), "build": build}:
            raise NumberError(f'{path} has no line build = "{LOCAL}" before its first table')
        texts[path] = after
    for path, text in texts.items():
        path.write_text(text)


def dump(package: dict) -> str:
    """As yurt-repo-ci writes it."""
    return json.dumps(package, indent=2, ensure_ascii=False) + "\n"


def committed(repo_root: Path, path: str) -> dict[tuple[str, str], dict]:
    """HEAD's entries of a packages/<name>.json, by version and build; none when HEAD has no such file."""

    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(repo_root), *args], check=True, capture_output=True, text=True).stdout

    if not git("ls-tree", "HEAD", "--", path):
        return {}
    return {(e["version"], e["build"]): e for e in json.loads(git("show", f"HEAD:{path}"))["versions"]}


def record(repo_root: Path, releases: str, ports_sha: str) -> None:
    if not COMMIT.fullmatch(ports_sha):
        raise NumberError(f"the yurt-ports commit {ports_sha!r} is not a 40-hex SHA")
    texts = {}
    for name, version, build in parse(releases):
        path = f"packages/{name}.json"
        try:
            package, older = json.loads((repo_root / path).read_text()), committed(repo_root, path)
            entries = {(e["version"], e["build"]): e for e in package["versions"]}
        except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
            raise NumberError(f"reading {path}: {type(error).__name__}: {error}") from error
        if (version, build) in older:
            raise NumberError(f"{name} {version}-{build} was published already")
        for release in [*older, (version, build)]:
            if release not in entries:
                raise NumberError(f"{path} has no {name} {'-'.join(release)}")
        for release, entry in older.items():
            if "ports_commit" in entry:
                entries[release]["ports_commit"] = entry["ports_commit"]
        entries[version, build]["ports_commit"] = ports_sha
        texts[repo_root / path] = dump(package)
    for file, text in texts.items():
        file.write_text(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    next_parser = sub.add_parser("next", help="print the releases this run publishes")
    write_parser = sub.add_parser("write", help="put the plan's numbers in the recipes")
    record_parser = sub.add_parser("record", help="add the yurt-ports commit to the new entries")
    for command in (next_parser, record_parser):
        command.add_argument("--repo-root", type=Path, required=True, help="the yurt-packages checkout")
    for command in (next_parser, write_parser):
        command.add_argument("--ports", type=Path, required=True, help="the yurt-ports checkout")
        command.add_argument("packages", nargs="+")
    for command in (write_parser, record_parser):
        command.add_argument("--releases", required=True, help="what `next` printed")
    record_parser.add_argument("--ports-sha", required=True, help="the yurt-ports commit the run builds")
    args = parser.parse_args(argv)
    try:
        if args.command == "next":
            print(plan(args.repo_root, args.ports, args.packages))
        elif args.command == "write":
            write(args.ports, args.releases, args.packages)
        else:
            record(args.repo_root, args.releases, args.ports_sha)
    except NumberError as error:
        print(f"::error::{error}", file=sys.stderr)  # stdout is the plan's
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
