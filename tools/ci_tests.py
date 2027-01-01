#!/usr/bin/env python3
"""Run the tests that a CI run needs.

Publishing makes two commits on main that only add package data. The tests of the scripts
already ran on the scripts those commits hold, so only the tests that read the committed data
have to run again. If the scripts failed there, that commit's run is the red one.

  scope  print `tests=data` for the first run of a push to main that changed nothing but
         package data, and `tests=all` for everything else, every doubt included
  data   run the tests in DATA_TESTS
  rest   run all other tests, in a copy of the tracked files without the package data, so a
         test that reads the data and is not in DATA_TESTS fails

`data` and `rest` together are `python3 -m unittest discover -s tests`.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import IO, Iterator, Mapping

ROOT = Path(__file__).resolve().parent.parent

# What publish-package.yml and release.yml commit. release.yml may also shorten
# tools/legacy_placeholder_bundles.txt; that is a file of the scripts, so it runs everything.
DATA_DIRS = ("artifacts/", "packages/", "index-bundles/")
DATA_FILES = ("index.json", "index.json.bundle")

# The tests that read that data from this checkout: a test, or a class for all its tests.
DATA_TESTS = (
    "test_publish_policy.PolicyTest.test_the_committed_repository",
    "test_publish_policy.DowngradeTest.test_the_committed_openssl",
    "test_publish_policy.ReadableTest.test_the_committed_repository_is_readable",
    "test_reference_lapack_pin.CommittedPinTest",
    "test_repo_signing.CommittedRepositoryTest",
)


def is_data(path: str) -> bool:
    return path in DATA_FILES or path.startswith(DATA_DIRS)


def scope(root: Path, env: Mapping[str, str]) -> tuple[str, str]:
    """("data" or "all", why)."""
    if env.get("GITHUB_EVENT_NAME") != "push" or env.get("GITHUB_REF") != "refs/heads/main":
        return "all", "not a push to main"
    if env.get("GITHUB_RUN_ATTEMPT") != "1":
        return "all", "a re-run"
    if env.get("FORCED") != "false":
        return "all", "a force-push"
    before, after = env.get("BEFORE", ""), env.get("GITHUB_SHA", "")
    if not all(re.fullmatch("[0-9a-f]{40}", sha) for sha in (before, after)) or before == "0" * 40:
        return "all", "no commit to compare with"
    try:
        # Fails too when `before` was not fetched.
        ancestor = subprocess.run(
            ["git", "-C", str(root), "merge-base", "--is-ancestor", before, after], capture_output=True
        )
        if ancestor.returncode != 0:
            return "all", f"{before} is not a known ancestor of {after}"
        # --no-renames: a rename shows both its paths.
        diff = subprocess.run(
            ["git", "-C", str(root), "diff", "--no-renames", "--name-only", "-z", before, after, "--"],
            capture_output=True,
        )
    except OSError as error:
        return "all", f"git did not run: {error}"
    if diff.returncode != 0:
        return "all", "git diff failed"
    paths = [os.fsdecode(path) for path in diff.stdout.split(b"\0") if path]
    if not paths:
        return "all", "nothing changed"
    for path in paths:
        if not is_data(path):
            return "all", f"{path!r} is not package data"
    return "data", f"only package data changed ({len(paths)} files)"


def run_tests(root: Path, names: list[str], log: IO[str]) -> int:
    env = {**os.environ, "PYTHONPATH": str(root / "tests")}
    command = [sys.executable, "-m", "unittest", "-v", *names]
    return subprocess.run(command, cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT).returncode


def data(root: Path, log: IO[str]) -> int:
    return run_tests(root, list(DATA_TESTS), log)


def test_ids(suite: unittest.TestSuite) -> Iterator[str]:
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from test_ids(test)
        else:
            yield test.id()


LIST = """
import sys, unittest
sys.path.insert(0, sys.argv[1])
import ci_tests
loader = unittest.TestLoader()
ids = list(ci_tests.test_ids(loader.discover("tests")))
if loader.errors:
    sys.exit("\\n".join(loader.errors))
print("\\n".join(ids))
"""


def rest(root: Path, log: IO[str]) -> int:
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp).resolve() / "repo"
        tracked = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], check=True, capture_output=True).stdout
        for path in filter(None, map(os.fsdecode, tracked.split(b"\0"))):
            if not is_data(path):
                (copy / path).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(root / path, copy / path, follow_symlinks=False)
        # In a process of its own: the tests' modules must come from the copy.
        listed = subprocess.run(
            [sys.executable, "-c", LIST, str(Path(__file__).resolve().parent)],
            cwd=copy, stdout=subprocess.PIPE, stderr=log, text=True,
        )
        if listed.returncode != 0:
            return listed.returncode
        names = [
            name for name in listed.stdout.split()
            if not any(name == named or name.startswith(f"{named}.") for named in DATA_TESTS)
        ]
        if not names:
            print("no tests found", file=log, flush=True)
            return 1
        code = run_tests(copy, names, log)
    if code != 0:
        print(
            "These tests ran without artifacts/, packages/, index-bundles/ and the index. "
            "One that reads them belongs in DATA_TESTS in tools/ci_tests.py.",
            file=log, flush=True,
        )
    return code


def main(argv: list[str]) -> int:
    if argv == ["scope"]:
        answer, why = scope(ROOT, os.environ)
        print(f"tests={answer}")
        print(f"tests={answer}: {why}", file=sys.stderr)
        return 0
    if argv in (["data"], ["rest"]):
        return {"data": data, "rest": rest}[argv[0]](ROOT, sys.stdout)
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
