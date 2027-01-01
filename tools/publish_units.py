#!/usr/bin/env python3
"""The build jobs of a Publish Package run, as JSON for the workflow's matrix.

`--package` is the workflow's choice, `--list` its `packages` input and `--packages` the names
that the workflow derives from both (env.PACKAGES). A choice is one job, with all its packages:
`python-set` has seven. With the choice `list`, every name of the `packages` input is a job.

The later jobs of the run, also those that can write, read the names from the input again. So the
input is refused here unless it is exactly names that Publish Package offers, one space between
them, none of them twice.

Standard library only: the workflow runs it with the runner's python3.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tomllib
from pathlib import Path

# Each package is a build job and a test job.
MOST = 30
PYTHON_SET = ("python", "numpy", "pyzmq", "jupyter-kernel", "python-seal", "python-dev", "python-browser")
# Published in a run of their own.
ALONE = {
    "python-set": "seven packages that share one build",
    "compiler-set": "three packages that share one build",
    "reference-lapack": "it takes up to 90 minutes, and python-set needs its pin",
    "pkg": "it is packed with the yurt-pkg commit that its port pins, a list with yurt-pkg's main",
    **{name: "python-set publishes it" for name in PYTHON_SET},
}


class ListError(Exception):
    pass


def offered() -> set[str]:
    """What a list may hold: the packages in the table of sources that are not in ALONE."""
    table = tomllib.loads(Path(__file__).with_name("source_archives.toml").read_text())
    return ({name for name in table if name != "no_copyleft"} | set(table["no_copyleft"])) - set(ALONE)


def units(package: str, typed: str, packages: str) -> list[dict[str, str]]:
    if package != "list":
        if typed:
            raise ListError("the packages input is only for package: list")
        return [{"package": package, "packages": packages}]
    if not re.fullmatch(r"[a-z0-9-]+( [a-z0-9-]+)+", typed):
        raise ListError("packages must be two or more package names with one space between them")
    names = typed.split(" ")
    if len(names) > MOST:
        raise ListError(f"packages has {len(names)} names, more than {MOST}")
    if len(set(names)) != len(names):
        raise ListError("packages has a name twice")
    known = offered()
    for name in names:
        if name in ALONE:
            raise ListError(f"{name} cannot be in a list: {ALONE[name]}")
        if name not in known:
            raise ListError(f"Publish Package does not offer {name}")
    return [{"package": name, "packages": name} for name in names]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    for option in ("--package", "--list", "--packages"):
        parser.add_argument(option, required=True)
    args = parser.parse_args()
    try:
        print(json.dumps(units(args.package, args.list, args.packages)))
    except ListError as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
