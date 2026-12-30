"""tools/ci_tests.py: which tests a CI run needs, and the two halves it runs them in."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import ci_tests  # noqa: E402

TOOL = ROOT / "tools" / "ci_tests.py"
GIT_ENV = {"GIT_CONFIG_GLOBAL": str(ROOT / "tests" / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1"}
ZERO = "0" * 40


class RepoCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "repo"
        self.root.mkdir()
        patch = mock.patch.dict(os.environ, GIT_ENV)
        patch.start()
        self.addCleanup(patch.stop)
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str) -> str:
        command = ["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@example.com", *args]
        return subprocess.run(command, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, **files: str | None) -> str:
        """Commit files given as path=text (None deletes); returns the commit."""
        for path, text in files.items():
            target = self.root / path
            if text is None:
                target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "c")
        return self.git("rev-parse", "HEAD")


class ScopeTest(RepoCase):
    def setUp(self) -> None:
        super().setUp()
        self.base = self.commit(**{"tools/a.py": "a\n" * 20, "packages/zlib.json": "z\n" * 20, "index.json": "1"})

    def scope(self, before: str | None = None, **env: str) -> str:
        event = {
            "GITHUB_EVENT_NAME": "push",
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_RUN_ATTEMPT": "1",
            "GITHUB_SHA": self.git("rev-parse", "HEAD"),
            "FORCED": "false",
            "BEFORE": self.base if before is None else before,
            **env,
        }
        return ci_tests.scope(self.root, event)[0]

    def test_a_publish_and_its_signature_need_the_data_tests_only(self) -> None:
        self.commit(**{"artifacts/zlib/1/zlib-1.yurtpkg": "x", "packages/zlib.json": "new"})
        self.assertEqual(self.scope(), "data")
        self.commit(**{
            "artifacts/zlib/1/zlib-1.yurtpkg.bundle": "x",
            "index-bundles/ab.bundle": "x",
            "index.json": "2",
            "index.json.bundle": "x",
            "packages/by-hash/ab.json": "x",
        })
        self.assertEqual(self.scope(), "data")

    def test_any_other_path_runs_everything(self) -> None:
        for path in [
            "tools/b.py", "tests/test_b.py", ".github/workflows/ci.yml", "README.md", "pins/a.json", "dist/a",
            "tools/packages/a.json", "packages.py", "artifacts-old/a", "index.json.py", "index.jsonx", "new/index.json",
            "tools/legacy_placeholder_bundles.txt", "tools/a\nb.py", "packages\n.py",
        ]:
            with self.subTest(path=path):
                before = self.git("rev-parse", "HEAD")
                self.commit(**{"packages/zlib.json": path, path: "x"})
                self.assertEqual(self.scope(before), "all")

    def test_a_rename_into_or_out_of_the_data_runs_everything(self) -> None:
        for old, new in [("tools/a.py", "packages/a.py"), ("packages/zlib.json", "tools/zlib.json")]:
            with self.subTest(old=old):
                before = self.git("rev-parse", "HEAD")
                self.git("mv", old, new)
                self.commit()
                self.assertEqual(self.scope(before), "all")

    def test_a_deleted_script_runs_everything(self) -> None:
        self.commit(**{"tools/a.py": None, "packages/zlib.json": "new"})
        self.assertEqual(self.scope(), "all")

    def test_every_commit_of_the_push_counts(self) -> None:
        self.commit(**{"tools/a.py": "changed"})
        self.commit(**{"packages/zlib.json": "new"})
        self.assertEqual(self.scope(), "all")

    def test_an_empty_diff_runs_everything(self) -> None:
        self.assertEqual(self.scope(), "all")
        self.commit()
        self.assertEqual(self.scope(), "all")

    def test_an_unusable_before_runs_everything(self) -> None:
        self.commit(**{"packages/zlib.json": "new"})
        for before in ["", ZERO, "1" * 40, "main", "HEAD~1", "--output=x", self.base[:12]]:
            with self.subTest(before=before):
                self.assertEqual(self.scope(before), "all")

    def test_a_force_push_runs_everything(self) -> None:
        old = self.commit(**{"packages/zlib.json": "old"})
        self.git("reset", "-q", "--hard", self.base)
        self.commit(**{"packages/zlib.json": "new"})
        self.assertEqual(self.scope(old), "all")  # not an ancestor
        self.assertEqual(self.scope(FORCED="true"), "all")
        self.assertEqual(self.scope(FORCED=""), "all")

    def test_a_before_that_was_not_fetched_runs_everything(self) -> None:
        self.commit(**{"packages/zlib.json": "1"})
        self.commit(**{"packages/zlib.json": "2"})
        clone = self.root.parent / "shallow"
        subprocess.run(["git", "clone", "-q", "--depth=2", f"file://{self.root}", str(clone)], check=True)
        self.root = clone
        self.assertEqual(self.scope(), "all")

    def test_only_the_first_attempt_of_a_push_to_main_is_reduced(self) -> None:
        self.commit(**{"packages/zlib.json": "new"})
        self.assertEqual(self.scope(), "data")
        for name, values in {
            "GITHUB_EVENT_NAME": ["pull_request", "workflow_dispatch", ""],
            "GITHUB_REF": ["refs/heads/other", "refs/pull/1/merge", ""],
            "GITHUB_RUN_ATTEMPT": ["2", "10", ""],
            "GITHUB_SHA": ["", "1" * 40],
        }.items():
            for value in values:
                with self.subTest(name=name, value=value):
                    self.assertEqual(self.scope(**{name: value}), "all")

    def test_a_failure_to_diff_runs_everything(self) -> None:
        self.commit(**{"packages/zlib.json": "new"})
        real = subprocess.run

        def broken_diff(command, **kwargs):
            if "diff" in command:
                # Even with a harmless path already printed.
                return subprocess.CompletedProcess(command, 128, b"packages/zlib.json\0", b"fatal")
            return real(command, **kwargs)

        with mock.patch.object(ci_tests.subprocess, "run", broken_diff):
            self.assertEqual(self.scope(), "all")
        with mock.patch.object(ci_tests.subprocess, "run", side_effect=OSError("no git")):
            self.assertEqual(ci_tests.scope(self.root, {
                "GITHUB_EVENT_NAME": "push", "GITHUB_REF": "refs/heads/main", "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_SHA": self.base, "FORCED": "false", "BEFORE": self.base,
            })[0], "all")

    def test_the_command_prints_one_step_output(self) -> None:
        self.commit(**{"packages/zlib.json": "new"})
        env = {**os.environ, "GITHUB_EVENT_NAME": "pull_request"}
        done = subprocess.run([sys.executable, str(TOOL), "scope"], env=env, capture_output=True, text=True)
        self.assertEqual((done.returncode, done.stdout), (0, "tests=all\n"), done.stderr)


class HalvesTest(RepoCase):
    """`data` runs the named tests, `rest` all others where the package data does not exist."""

    READS = (
        "import unittest\nfrom pathlib import Path\n"
        "class T(unittest.TestCase):\n"
        "    def test_reads(self):\n"
        "        (Path(__file__).resolve().parent.parent / 'packages/zlib.json').read_text()\n"
        "    def test_plain(self):\n"
        "        (Path(__file__).resolve().parent.parent / 'tools/a.py').read_text()\n"
    )

    def setUp(self) -> None:
        super().setUp()
        self.commit(**{"tools/a.py": "a", "packages/zlib.json": "z", "tests/test_x.py": self.READS})

    def run_half(self, half: str, named: tuple[str, ...]) -> tuple[int, str]:
        with tempfile.TemporaryFile("w+") as log:
            with mock.patch.object(ci_tests, "DATA_TESTS", named):
                code = getattr(ci_tests, half)(self.root, log)
            log.seek(0)
            return code, log.read()

    def test_a_test_that_reads_package_data_and_is_not_named_fails(self) -> None:
        code, log = self.run_half("rest", ())
        self.assertNotEqual(code, 0)
        self.assertIn("ERROR: test_reads", log)
        self.assertNotIn("ERROR: test_plain", log)
        self.assertIn("DATA_TESTS", log)

    def test_the_halves_are_the_whole(self) -> None:
        named = ("test_x.T.test_reads",)
        code, log = self.run_half("rest", named)
        self.assertEqual(code, 0, log)
        self.assertIn("test_plain", log)
        self.assertNotIn("test_reads", log)
        code, log = self.run_half("data", named)
        self.assertEqual(code, 0, log)
        self.assertIn("test_reads", log)
        self.assertNotIn("test_plain", log)
        # A class names all its tests.
        self.assertIn("Ran 2 tests", self.run_half("data", ("test_x.T",))[1])

    def test_a_named_test_that_does_not_exist_fails(self) -> None:
        self.assertNotEqual(self.run_half("data", ("test_x.T.test_gone",))[0], 0)

    def test_a_test_file_that_does_not_load_fails(self) -> None:
        self.commit(**{"tests/test_y.py": "import no_such_module\n"})
        code, log = self.run_half("rest", ("test_x.T.test_reads",))
        self.assertNotEqual(code, 0)
        self.assertIn("no_such_module", log)


class CiWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.jobs = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text())["jobs"]
        self.steps = self.jobs["rustup-dist-publish"]["steps"]

    def test_both_required_jobs_always_run(self) -> None:
        self.assertEqual(set(self.jobs), {"rustup-dist-publish", "bundles"})
        for name, job in self.jobs.items():
            self.assertFalse({"if", "needs", "permissions"} & set(job), name)
        for step in self.jobs["bundles"]["steps"]:
            self.assertNotIn("if", step)

    def test_only_the_rest_of_the_tests_is_conditional(self) -> None:
        # Any answer but "data" runs everything, a missing one included.
        conditions = {step["run"]: step["if"] for step in self.steps if "if" in step}
        self.assertEqual(conditions, {
            # Also after a failure in the data, so a pull request shows both.
            "python3 tools/ci_tests.py rest": "${{ !cancelled() && steps.scope.outputs.tests != 'data' }}",
        })
        self.assertIn("python3 tools/ci_tests.py data", [step.get("run") for step in self.steps])
        for step in self.steps:
            self.assertNotIn("continue-on-error", step)

    def test_the_decision_gets_the_push_from_the_event(self) -> None:
        step = next(step for step in self.steps if step.get("id") == "scope")
        self.assertEqual(step["run"], 'python3 tools/ci_tests.py scope >> "$GITHUB_OUTPUT"')
        self.assertEqual(step["env"], {"BEFORE": "${{ github.event.before }}", "FORCED": "${{ github.event.forced }}"})


if __name__ == "__main__":
    unittest.main()
