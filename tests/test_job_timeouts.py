"""Publish Package and CI jobs have time limits, so a hang fails fast instead of holding a runner
for GitHub's 6-hour default."""

from __future__ import annotations

import unittest
from pathlib import Path

try:
    import yaml
except ImportError as error:  # fail loudly: the workflow tests must never be skipped
    raise ImportError("PyYAML is required for the workflow tests: pip install pyyaml==6.0.2") from error

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"


class JobTimeoutTest(unittest.TestCase):
    def test_limits(self) -> None:
        # Publish Package: the slowest of its first 39 runs took 19.9 minutes. clang packs a
        # pinned yurt-clang release (no LLVM build). reference-lapack compiles LAPACK in Yurt; the
        # Python set links the pinned release: 90 until a run of it is measured, then about 2x.
        # The CI jobs take a few minutes.
        jobs = yaml.safe_load((WORKFLOWS / "publish-package.yml").read_text())["jobs"]
        self.assertEqual(
            jobs["build"]["timeout-minutes"],
            "${{ matrix.package == 'python-set' && 90 || matrix.package == 'reference-lapack' && 90 || 45 }}",
        )
        # The Python set's seven checks took about 23 minutes on a Mac; Ubuntu runners are slower.
        test = yaml.safe_load((WORKFLOWS / "test-packages.yml").read_text())["jobs"]["test"]
        self.assertEqual(test["timeout-minutes"], 120)
        # Checkouts and checks; and moving the archives, a few hundred MB, into one artifact.
        self.assertEqual(jobs["plan"]["timeout-minutes"], 10)
        self.assertEqual(jobs["collect"]["timeout-minutes"], 10)
        # The publish job builds yurt-repo-ci from cold and commits.
        self.assertEqual(jobs["publish"]["timeout-minutes"], 20)
        # Downloads of a few hundred MB at most, and their upload.
        self.assertEqual(jobs["sources"]["timeout-minutes"], 20)
        self.assertEqual(jobs["source-release"]["timeout-minutes"], 10)
        # The push job runs git only.
        self.assertEqual(jobs["push"]["timeout-minutes"], 10)
        for name, job in yaml.safe_load((WORKFLOWS / "ci.yml").read_text())["jobs"].items():
            self.assertEqual(job["timeout-minutes"], 10, name)


if __name__ == "__main__":
    unittest.main()
