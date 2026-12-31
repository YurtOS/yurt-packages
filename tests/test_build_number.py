"""tools/build_number.py, and where publish-package.yml runs it.

A recipe says `build = "local"`. The publish run computes the number from what is published, writes
it in the recipes of each job's checkout, and records the yurt-ports commit in the new entries.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

try:
    import yaml
except ImportError as error:  # fail loudly: the workflow tests must never be skipped
    raise ImportError("PyYAML is required for the workflow tests: pip install pyyaml==6.0.2") from error

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import build_number  # noqa: E402
from publish_units import PYTHON_SET  # noqa: E402

PUBLISH = ROOT / ".github" / "workflows" / "publish-package.yml"
GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": str(ROOT / "tests" / "gitconfig"),
    "GIT_CONFIG_NOSYSTEM": "1",
}
OLD_COMMIT, NEW_COMMIT = "a" * 40, "b" * 40


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True, text=True).stdout.strip()


class NumberCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.repo, self.ports = self.base / "yurt-packages", self.base / "yurt-ports"
        (self.repo / "packages").mkdir(parents=True)

    def metadata(self, name: str) -> Path:
        return self.repo / "packages" / f"{name}.json"

    def publish(self, name: str, *releases: tuple, **fields) -> None:
        """packages/<name>.json with these (version, build[, more fields]) entries."""
        versions = [{"version": r[0], "build": r[1], "yanked": False, **(r[2] if len(r) > 2 else {})} for r in releases]
        self.metadata(name).write_text(json.dumps({"name": name, "versions": versions}, indent=2) + "\n")

    def recipe(self, port: str, version: str, build: str = 'build = "local"', name: str = "") -> Path:
        path = self.ports / "ports" / port / "yurt-pack.toml"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'# {port}\nname = "{name or port}"\nversion = "{version}"\n{build}\n\n[x]\nbuild = "local"\n')
        return path

    def run_tool(self, command: str, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = build_number.main([command, *args])
        return code, out.getvalue().strip(), err.getvalue()

    def next(self, *packages: str) -> tuple[int, str, str]:
        return self.run_tool("next", "--repo-root", str(self.repo), "--ports", str(self.ports), *packages)

    def write(self, releases: str, *packages: str) -> tuple[int, str, str]:
        return self.run_tool("write", "--ports", str(self.ports), "--releases", releases, *packages)

    def record(self, releases: str, ports_sha: str = NEW_COMMIT) -> tuple[int, str, str]:
        return self.run_tool("record", "--repo-root", str(self.repo), "--releases", releases, "--ports-sha", ports_sha)

    def assert_refused(self, result: tuple[int, str, str], *fragments: str) -> None:
        code, out, err = result
        self.assertEqual((code, out), (1, ""), err)
        self.assertTrue(err.startswith("::error::"), err)
        for fragment in fragments:
            self.assertIn(fragment, err)


class NextTest(NumberCase):
    def test_the_number_after_the_highest_published_one(self) -> None:
        yanked = {"yanked": True}
        for releases, expected in (
            ((), "yurt_0"),  # the file has no release
            ((("1.8.1", "yurt_7"),), "yurt_0"),  # another version
            ((("1.8.2", "yurt_0"),), "yurt_1"),
            ((("1.8.2", "yurt_10"), ("1.8.2", "yurt_9"), ("1.8.1", "yurt_20")), "yurt_11"),
            ((("1.8.2", "yurt_1"), ("1.8.2", "yurt_2", yanked)), "yurt_3"),
            ((("1.8.2", "1"),), "yurt_1"),  # pkg ranks another form as 0
        ):
            with self.subTest(releases=releases):
                self.publish("jq", *releases)
                self.recipe("jq", "1.8.2")
                self.assertEqual(self.next("jq"), (0, f"jq/1.8.2/{expected}", ""))

    def test_a_package_that_is_not_published_starts_at_0(self) -> None:
        self.recipe("patch", "2.8.0")
        self.assertEqual(self.next("patch")[:2], (0, "patch/2.8.0/yurt_0"))

    def test_each_package_of_a_list_has_its_own_number(self) -> None:
        self.publish("jq", ("1.8.2", "yurt_4"))
        self.publish("xz", ("5.8.1", "yurt_0"))
        for name, version in (("jq", "1.8.2"), ("xz", "5.8.1"), ("zstd", "1.5.7")):
            self.recipe(name, version)
        self.assertEqual(self.next("jq", "xz", "zstd")[:2], (0, "jq/1.8.2/yurt_5 xz/5.8.1/yurt_1 zstd/1.5.7/yurt_0"))

    def test_the_python_set_shares_the_highest_number(self) -> None:
        for name in PYTHON_SET:
            self.recipe(name, "2.0.0")
        self.publish("python", ("2.0.0", "yurt_3"))
        self.publish("numpy", ("2.0.0", "yurt_5"))
        self.assertEqual(self.next(*PYTHON_SET)[:2], (0, " ".join(f"{name}/2.0.0/yurt_6" for name in PYTHON_SET)))

    def test_a_recipe_with_a_number_is_refused(self) -> None:
        for build, reason in (('build = "yurt_4"', 'must say build = "local"'), ("", "build")):
            with self.subTest(build=build):
                self.recipe("jq", "1.8.2", build)
                self.assert_refused(self.next("jq"), "jq", reason)

    def test_unreadable_or_unexpected_input_is_refused(self) -> None:
        self.assert_refused(self.next("jq"), "yurt-pack.toml")
        self.recipe("jq", "1.8.2", name="xz")
        self.assert_refused(self.next("jq"), "names xz")
        self.recipe("jq", "1.8 2")
        self.assert_refused(self.next("jq"), "unexpected version")
        self.recipe("jq", "1.8.2")
        for text in ("{", "[]", '{"versions": [{"version": "1.8.2"}]}'):
            self.metadata("jq").write_text(text)
            self.assert_refused(self.next("jq"), "packages/jq.json")


class WriteTest(NumberCase):
    def test_only_the_recipe_s_build_line_changes(self) -> None:
        jq, xz = self.recipe("jq", "1.8.2"), self.recipe("xz", "5.8.1")
        before = jq.read_text()
        code, _, err = self.write("jq/1.8.2/yurt_5 xz/5.8.1/yurt_1", "jq")
        self.assertEqual(code, 0, err)
        self.assertEqual(jq.read_text(), before.replace('build = "local"', 'build = "yurt_5"', 1))
        self.assertEqual(tomllib.loads(xz.read_text())["build"], "local", "only the packages that are named")

    def test_a_comment_after_the_value_stays(self) -> None:
        path = self.recipe("jq", "1.8.2", 'build="local"  # set by the publish')
        self.assertEqual(self.write("jq/1.8.2/yurt_5", "jq")[0], 0)
        self.assertIn('build = "yurt_5"  # set by the publish\n', path.read_text())

    def test_it_refuses_and_writes_nothing(self) -> None:
        self.recipe("jq", "1.8.2")
        numbered = self.recipe("xz", "5.8.1", 'build = "yurt_4"')
        before = numbered.read_text()
        for releases, packages, reason in (
            ("xz/5.8.1/yurt_5", ("xz",), 'must say build = "local"'),
            ("jq/1.8.2/yurt_5 xz/5.8.1/yurt_5", ("jq", "xz"), 'must say build = "local"'),
            ("jq/1.8.3/yurt_5", ("jq",), "1.8.3"),
            ("xz/5.8.1/yurt_5", ("jq",), "no single release"),
            ("jq/1.8.2/yurt_5 jq/1.8.2/yurt_6", ("jq",), "no single release"),
            ("jq/1.8.2/local", ("jq",), "unexpected release"),
            ("jq/1.8.2/1", ("jq",), "unexpected release"),
            ("jq/1.8.2", ("jq",), "unexpected release"),
            ("", ("jq",), "no single release"),
        ):
            with self.subTest(releases=releases, packages=packages):
                self.assert_refused(self.write(releases, *packages), reason)
                self.assertEqual(tomllib.loads((self.ports / "ports/jq/yurt-pack.toml").read_text())["build"], "local")
                self.assertEqual(numbered.read_text(), before)


class RecordTest(NumberCase):
    def commit(self) -> None:
        git(self.repo, "init", "-q")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "published")

    def commits(self, name: str) -> list[str | None]:
        return [entry.get("ports_commit") for entry in json.loads(self.metadata(name).read_text())["versions"]]

    def test_the_new_entry_gets_the_commit_and_the_older_ones_keep_theirs(self) -> None:
        recorded = {"ports_commit": OLD_COMMIT}
        self.publish("jq", ("1.8.2", "yurt_0"), ("1.8.2", "yurt_1", recorded))
        self.commit()
        # yurt-repo-ci writes the file again and drops the fields it does not know.
        self.publish("jq", ("1.8.2", "yurt_0"), ("1.8.2", "yurt_1"), ("1.8.2", "yurt_2"))
        self.publish("patch", ("2.8.0", "yurt_0"))  # new: not in HEAD
        code, _, err = self.record("jq/1.8.2/yurt_2 patch/2.8.0/yurt_0")
        self.assertEqual(code, 0, err)
        self.assertEqual(self.commits("jq"), [None, OLD_COMMIT, NEW_COMMIT])
        self.assertEqual(self.commits("patch"), [NEW_COMMIT])
        diff = git(self.repo, "diff", "--numstat", "HEAD", "--", "packages/jq.json").split()
        self.assertEqual(diff[1], "0", "the older entries are as they were")

    def test_it_refuses_metadata_without_the_new_release_or_an_older_one(self) -> None:
        self.publish("jq", ("1.8.2", "yurt_1", {"ports_commit": OLD_COMMIT}))
        self.commit()
        self.assert_refused(self.record("jq/1.8.2/yurt_2"), "jq 1.8.2-yurt_2")
        self.publish("jq", ("1.8.2", "yurt_2"))
        self.assert_refused(self.record("jq/1.8.2/yurt_2"), "jq 1.8.2-yurt_1")
        self.publish("jq", ("1.8.2", "yurt_1"), ("1.8.2", "yurt_2"))
        self.assert_refused(self.record("jq/1.8.2/yurt_2", "main"), "40-hex")
        self.assert_refused(self.record("jq/1.8.2/yurt_1"), "already")

    def test_the_committed_metadata_is_written_as_it_is(self) -> None:
        for path in sorted((ROOT / "packages").glob("*.json")):
            with self.subTest(path.name):
                self.assertEqual(build_number.dump(json.loads(path.read_text())), path.read_text())


class WorkflowTest(NumberCase):
    WRITE = "Write the build numbers in the recipes"

    def setUp(self) -> None:
        super().setUp()
        self.jobs = yaml.safe_load(PUBLISH.read_text())["jobs"]

    def names(self, job: str) -> list[str]:
        return [step.get("name") for step in self.jobs[job]["steps"]]

    def step(self, job: str, name: str) -> dict:
        return self.jobs[job]["steps"][self.names(job).index(name)]

    def test_every_job_that_reads_a_recipe_has_the_plan_s_numbers(self) -> None:
        for job, first_reader in (
            ("plan", "Publish only a new version"),
            ("build", "Build dependency stages"),
            ("publish", "Publish only a new version"),
        ):
            with self.subTest(job):
                names, step = self.names(job), self.step(job, self.WRITE)
                source = "steps.release" if job == "plan" else "needs.plan"
                self.assertEqual(step["env"], {"RELEASES": "${{ %s.outputs.releases }}" % source})
                self.assertNotIn("if", step)
                self.assertEqual(
                    step["run"].strip(),
                    'python3 yurt-packages/tools/build_number.py write --ports yurt-ports --releases "$RELEASES" $PACKAGES',
                )
                self.assertLess(names.index("Check out yurt-ports"), names.index(self.WRITE))
                self.assertLess(names.index("Check out yurt-packages"), names.index(self.WRITE))
                self.assertLess(names.index(self.WRITE), names.index(first_reader))
        self.assertLess(self.names("plan").index("Record the release"), self.names("plan").index(self.WRITE))

    def test_the_source_archives_get_the_plan_s_numbers_and_the_committed_recipes(self) -> None:
        self.assertNotIn(self.WRITE, self.names("sources"))
        step = self.step("sources", "Make the source archives")
        self.assertEqual(step["env"], {"RELEASES": "${{ needs.plan.outputs.releases }}"})
        self.assertIn('--releases "$RELEASES"', step["run"])

    def test_the_commit_is_recorded_between_the_metadata_and_the_commit(self) -> None:
        names = self.names("publish")
        step = self.step("publish", "Record the yurt-ports commit")
        self.assertEqual(
            step["env"],
            {"RELEASES": "${{ needs.plan.outputs.releases }}", "PORTS_SHA": "${{ needs.plan.outputs.ports_sha }}"},
        )
        self.assertIn('build_number.py record --repo-root yurt-packages', step["run"])
        self.assertLess(names.index("Publish package metadata"), names.index("Record the yurt-ports commit"))
        self.assertLess(names.index("Record the yurt-ports commit"), names.index("Commit repository update"))

    def run_step(self, name: str, packages: str) -> tuple[int, str]:
        done = subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", self.step("plan", name)["run"]],
            cwd=self.base, env={**GIT_ENV, "PACKAGES": packages}, capture_output=True, text=True,
        )
        return done.returncode, done.stdout + done.stderr

    def test_a_run_that_waited_for_another_publish_of_its_package_stops(self) -> None:
        name = "Nothing was published while this run waited"
        self.assertEqual(self.step("plan", name)["if"], "${{ !inputs.dry_run }}")
        self.assertLess(self.names("plan").index(name), self.names("plan").index("Record the release"))
        self.repo.rename(self.base / "origin")
        self.repo = self.base / "origin"
        self.publish("jq", ("1.8.2", "yurt_0"))
        self.publish("xz", ("5.8.1", "yurt_0"))
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "dispatched on")
        git(self.base, "clone", "-q", "--depth=1", self.repo.as_uri(), "yurt-packages")
        self.assertEqual(self.run_step(name, "jq xz")[0], 0)
        self.publish("jq", ("1.8.2", "yurt_0"), ("1.8.2", "yurt_1"))
        self.publish("zstd", ("1.5.7", "yurt_0"))
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "the run before")
        for packages, moved in (("jq xz", "packages/jq.json"), ("zstd", "packages/zstd.json"), ("xz", "")):
            with self.subTest(packages):
                code, out = self.run_step(name, packages)
                self.assertEqual(code, 1 if moved else 0, out)
                if moved:
                    self.assertIn("::error::", out)
                    self.assertIn(moved, out)
                    self.assertIn("Dispatch it again", out)


if __name__ == "__main__":
    unittest.main()
