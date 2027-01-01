"""Publish Package with a list: which lists it takes, and how the builds become one artifact."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from fnmatch import fnmatchcase
from pathlib import Path

try:
    import yaml
except ImportError as error:  # fail loudly: the workflow tests must never be skipped
    raise ImportError("PyYAML is required for the workflow tests: pip install pyyaml==6.0.2") from error

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = yaml.safe_load((ROOT / ".github/workflows/publish-package.yml").read_text())
JOBS = WORKFLOW["jobs"]
INPUTS = WORKFLOW[True]["workflow_dispatch"]["inputs"]  # `on` is YAML's True
sys.path.insert(0, str(ROOT / "tools"))
import publish_units  # noqa: E402

OWN_RUN = {"python-set", "compiler-set", "reference-lapack", "pkg"}


def units(package: str, typed: str, packages: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, ROOT / "tools/publish_units.py", "--package", package, "--list", typed, "--packages", packages],
        capture_output=True, text=True,
    )


def archive(name: str) -> str:
    return f"{name}-1.0-yurt_2.yurtpkg"


def made(packages: str) -> dict[str, str]:
    """An artifact with the archives of these packages: file name to content."""
    return {archive(name): f"{name}'s archive" for name in packages.split()}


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

    def test_the_python_set_is_the_one_the_workflow_builds(self) -> None:
        built = re.search(r"inputs\.package == 'python-set' && '([^']+)'", WORKFLOW["env"]["PACKAGES"])
        self.assertEqual(" ".join(publish_units.PYTHON_SET), built[1])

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

    def download(self, package: str, artifacts: dict[str, dict[str, str]], temp: Path) -> None:
        """Lays the artifacts out as actions/download-artifact does at the pinned commit
        (src/download-artifact.ts): each in a folder of its name, but straight in `path` with
        merge-multiple or when only one matches the pattern."""
        step = next(step for step in JOBS["collect"]["steps"] if step["name"] == "Download the archives")
        self.assertEqual(step["uses"], "actions/download-artifact@9000827ccba6bdab643e8b6fd33ac0654aef8333")
        options = dict(step["with"])
        self.assertEqual(
            options.pop("path"),
            "${{ runner.temp }}/built/${{ inputs.package != 'list' && format('built-{0}', inputs.package) || '' }}",
        )
        path = temp / "built" / ("" if package == "list" else f"built-{package}")
        pattern, merge = options.pop("pattern"), options.pop("merge-multiple", False)
        self.assertEqual(options, {})
        matched = {name: files for name, files in artifacts.items() if fnmatchcase(name, pattern)}
        for name, files in matched.items():
            folder = path if merge or len(matched) == 1 else path / name
            folder.mkdir(parents=True, exist_ok=True)
            for file, text in files.items():
                (folder / file).write_text(text)

    def collect(self, package: str, packages: str, artifacts: dict[str, dict[str, str]], link: str = ""):
        """Runs the job on these artifacts: the script's result, its output and the files it uploads."""
        step = next(step for step in JOBS["collect"]["steps"] if step["name"] == "Hash the archives")
        self.assertEqual(step["env"], {
            "UNITS": "${{ needs.plan.outputs.units }}", "RELEASES": "${{ needs.plan.outputs.releases }}",
        })
        with tempfile.TemporaryDirectory() as directory:
            temp = Path(directory)
            self.download(package, artifacts, temp)
            if link:
                (temp / "built" / link).unlink()
                (temp / "built" / link).symlink_to("/etc/hosts")
            output = temp / "output"
            output.touch()
            done = subprocess.run(
                ["bash", "-c", step["run"]], capture_output=True, text=True,
                env={**os.environ, "RUNNER_TEMP": directory, "GITHUB_OUTPUT": str(output),
                     "UNITS": units(package, packages if package == "list" else "", packages).stdout,
                     "RELEASES": " ".join(f"{name}/1.0/yurt_2" for name in packages.split())},
            )
            uploaded = {file.name: file.read_text() for file in temp.glob("package/*")}
            return done, output.read_text(), uploaded

    def takes(self, package: str, packages: str, artifacts: dict[str, dict[str, str]]) -> None:
        done, output, uploaded = self.collect(package, packages, artifacts)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        archives = {file: text for files in artifacts.values() for file, text in files.items()}
        self.assertEqual(uploaded, archives)
        shas = [f"{n}={hashlib.sha256(archives[archive(n)].encode()).hexdigest()}" for n in packages.split()]
        self.assertEqual(output, f"sha256s={' '.join(shas)}\n")

    def refuses(self, package: str, packages: str, artifacts: dict[str, dict[str, str]], link: str = "") -> None:
        done, output, uploaded = self.collect(package, packages, artifacts, link)
        self.assertEqual((done.returncode, output, uploaded), (1, "", {}), artifacts)
        self.assertIn("::error::", done.stdout)

    def test_a_list_is_one_artifact_per_package(self) -> None:
        self.takes("list", "jq xz", {"built-jq": made("jq"), "built-xz": made("xz")})

    def test_one_unit_is_one_artifact(self) -> None:
        self.takes("jq", "jq", {"built-jq": made("jq")})
        python_set = " ".join(publish_units.PYTHON_SET)
        self.takes("python-set", python_set, {"built-python-set": made(python_set)})

    def test_a_build_job_cannot_add_a_file(self) -> None:
        for extra in (archive("xz"), "zstd-1.0-yurt_2.yurtpkg", ".hidden"):
            for order in (("jq", "xz"), ("xz", "jq")):
                artifacts = {f"built-{name}": made(name) for name in order}
                artifacts["built-jq"][extra] = "made by jq's build job"
                self.refuses("list", "jq xz", artifacts)
            self.refuses("jq", "jq", {"built-jq": {**made("jq"), extra: "made by jq's build job"}})

    def test_a_missing_archive_is_refused(self) -> None:
        self.refuses("list", "jq xz", {"built-jq": made("jq")})
        self.refuses("list", "jq xz", {"built-jq": made("jq xz")})
        self.refuses("list", "jq xz", {"built-jq": made("jq"), "built-xz": {"xz-1.1-yurt_2.yurtpkg": "xz"}})
        self.refuses("list", "jq xz", {"built-jq": made("xz"), "built-xz": made("jq")})
        self.refuses("python-set", " ".join(publish_units.PYTHON_SET), {"built-python-set": made("python numpy")})

    def test_another_artifact_is_refused(self) -> None:
        self.refuses("list", "jq xz", {"built-jq": made("jq"), "built-xz": made("xz"), "built-zstd": made("zstd")})
        self.refuses("jq", "jq", {"built-jq": made("jq"), "built-xz": made("xz")})
        self.refuses("jq", "jq", {"built-jq": made("jq"), "built-xz": made("jq")})

    def test_a_link_is_refused(self) -> None:
        both = {"built-jq": made("jq"), "built-xz": made("xz")}
        for name in ("jq", "xz"):
            self.refuses("list", "jq xz", both, link=f"built-{name}/{archive(name)}")


if __name__ == "__main__":
    unittest.main()
