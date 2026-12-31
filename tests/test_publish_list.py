"""Publish Package with a list: which lists it takes, and how the builds become one artifact."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

try:
    import yaml
except ImportError as error:  # fail loudly: the workflow tests must never be skipped
    raise ImportError("PyYAML is required for the workflow tests: pip install pyyaml==6.0.2") from error

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/publish-package.yml").read_text())
JOBS = WORKFLOW["jobs"]
INPUTS = WORKFLOW[True]["workflow_dispatch"]["inputs"]  # `on` is YAML's True
OWN_RUN = {"python-set", "compiler-set", "reference-lapack", "pkg"}


def units(package: str, typed: str, packages: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, ROOT / "tools/publish_units.py", "--package", package, "--list", typed, "--packages", packages],
        capture_output=True, text=True,
    )


class UnitsTest(unittest.TestCase):
    def refused(self, typed: str, why: str, package: str = "list") -> None:
        done = units(package, typed, typed)
        self.assertEqual((done.returncode, done.stdout), (1, ""), typed)
        self.assertIn(why, done.stderr)

    def test_a_list_is_one_build_per_package(self) -> None:
        done = units("list", "jq xz zstd", "jq xz zstd")
        self.assertEqual(json.loads(done.stdout), [{"package": n, "packages": n} for n in ("jq", "xz", "zstd")])

    def test_a_single_choice_is_one_build_with_all_its_packages(self) -> None:
        for package, packages in {"jq": "jq", "compiler-set": "yurt-sdk-libs clang flang"}.items():
            done = units(package, "", packages)
            self.assertEqual(json.loads(done.stdout), [{"package": package, "packages": packages}])

    def test_every_other_choice_can_be_in_a_list(self) -> None:
        names = sorted(set(INPUTS["package"]["options"]) - OWN_RUN - {"list"})
        for at in range(0, len(names), 20):
            part = " ".join([*names[at:at + 20], "jq"] if "jq" not in names[at:at + 20] else names[at:at + 20])
            self.assertEqual(units("list", part, part).returncode, 0, part)

    def test_what_needs_a_run_of_its_own_is_refused(self) -> None:
        for name in [*OWN_RUN, "python", "python-browser"]:
            self.refused(f"jq {name}", f"{name} cannot be in a list")

    def test_anything_but_offered_names_is_refused(self) -> None:
        for typed in ("", "jq", "jq  xz", " jq xz", "jq xz ", "jq\nxz", "jq xz\n", "jq,xz", "jq *", "jq $(id)", "jq ../xz"):
            self.refused(typed, "one space between them")
        self.refused("jq sudo", "does not offer sudo")
        self.refused("jq xz jq", "twice")
        self.refused(" ".join(f"p{n}" for n in range(31)), "more than 30")
        self.refused("jq xz", "only for package: list", package="jq")


class WorkflowTest(unittest.TestCase):
    def test_the_input_reaches_no_shell_as_text(self) -> None:
        self.assertEqual(INPUTS["packages"]["default"], "")
        for name, job in JOBS.items():
            for step in job.get("steps", []):
                self.assertNotIn("${{", step.get("run", ""), (name, step["name"]))

    def test_the_input_is_checked_first_and_every_other_job_waits_for_it(self) -> None:
        names = [step["name"] for step in JOBS["plan"]["steps"]]
        self.assertEqual(names[:3], ["Runs on main only", "Check out yurt-packages", "The packages to build"])
        for name, job in JOBS.items():
            seen, queue = set(), [name]
            while queue:
                needs = JOBS[queue.pop()].get("needs", [])
                new = {needs} if isinstance(needs, str) else set(needs)
                queue += new - seen
                seen |= new
            self.assertTrue(name == "plan" or "plan" in seen, name)
            self.assertNotIn("always()", str(job.get("if", "")), name)

    def test_the_jobs_that_publish_read_the_names_from_the_input(self) -> None:
        self.assertTrue(WORKFLOW["env"]["PACKAGES"].startswith("${{ inputs.package == 'list' && inputs.packages || "))
        for name in ("plan", "publish", "sources", "source-release", "push"):
            self.assertNotIn("PACKAGES", JOBS[name].get("env", {}))
            for step in JOBS[name]["steps"]:
                self.assertNotIn("PACKAGES", step.get("env", {}), name)

    def test_builds_and_tests_run_in_parallel_and_show_every_failure(self) -> None:
        for name in ("build", "test"):
            self.assertEqual(JOBS[name]["strategy"], {
                "fail-fast": False, "matrix": {"include": "${{ fromJSON(needs.plan.outputs.units) }}"},
            })
        self.assertEqual(JOBS["build"]["env"]["PACKAGES"], "${{ matrix.packages }}")
        upload = next(step for step in JOBS["build"]["steps"] if step["name"] == "Upload the archives")
        self.assertEqual(upload["with"]["name"], "built-${{ matrix.package }}")


class CollectTest(unittest.TestCase):
    def test_it_has_no_token_and_no_checkout(self) -> None:
        self.assertEqual(JOBS["collect"]["permissions"], {})
        text = yaml.safe_dump(JOBS["collect"])
        for word in ("secrets.", "github.token", "actions/checkout"):
            self.assertNotIn(word, text)

    def collect(self, files: list[str]) -> tuple[subprocess.CompletedProcess[str], str]:
        step = next(step for step in JOBS["collect"]["steps"] if step["name"] == "Hash the archives")
        with tempfile.TemporaryDirectory() as directory:
            package = Path(directory, "package")
            package.mkdir()
            for name in files:
                (package / name).write_text(name)
            output = Path(directory, "output")
            output.touch()
            done = subprocess.run(
                ["bash", "-c", step["run"]], capture_output=True, text=True,
                env={**os.environ, "RUNNER_TEMP": directory, "GITHUB_OUTPUT": str(output),
                     "RELEASES": "jq/1.8.1/yurt_2 xz/5.8.1/1"},
            )
            return done, output.read_text()

    def test_it_takes_exactly_the_archives_of_the_recipes(self) -> None:
        jq, xz = "jq-1.8.1-yurt_2.yurtpkg", "xz-5.8.1-1.yurtpkg"
        done, output = self.collect([jq, xz])
        self.assertEqual(done.returncode, 0, done.stderr)
        jq_sha, xz_sha = (hashlib.sha256(name.encode()).hexdigest() for name in (jq, xz))
        self.assertEqual(output, f"sha256s=jq={jq_sha} xz={xz_sha}\n")
        for files in ([jq], [jq, "xz-5.8.2-1.yurtpkg"], [jq, xz, "zstd-1-1.yurtpkg"], [jq, xz, ".hidden"]):
            done, output = self.collect(files)
            self.assertEqual((done.returncode, output), (1, ""), files)


if __name__ == "__main__":
    unittest.main()
