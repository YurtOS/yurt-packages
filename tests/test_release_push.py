"""Runs release.yml's hand-over (sign job) and push job steps against a local bare repository.

The sign job runs third-party code (pip, setup-python, cosign), so it holds no write
credential: it commits the signed index and bundles that one commit ("Commit the signed
index"). The push job, the only one in the main-writer environment, checks out main, checks
the hand-over ("Check the handover", "Verify the commit") and pushes ("Push to main"). It
must refuse anything but one commit on the sign job's start that changes only the signed
paths, as a poisoned sign job could hand over anything. Each test runs the steps' scripts
with bash, each with only the env the workflow gives it.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

try:
    import yaml
except ImportError as error:  # fail loudly: the workflow tests must never be skipped
    raise ImportError("PyYAML is required for the workflow tests: pip install pyyaml==6.0.2") from error

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support_checkout import checkout_like_actions, missing_objects  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
RELEASE = ROOT / ".github" / "workflows" / "release.yml"
REAL_GIT = shutil.which("git")
OLD_BUNDLE = "artifacts/zlib/1.3.1/zlib-1.3.1-1.yurtpkg.bundle"
NEW_BUNDLE = "artifacts/zstd/1.5.7/zstd-1.5.7-1.yurtpkg.bundle"
METADATA = '{"name": "zstd"}\n'
INDEX = '{"index_version": 40}\n'


def copy_of(text: str) -> str:
    return f"packages/by-hash/{hashlib.sha256(text.encode()).hexdigest()}.json"


def named(index: str) -> str:
    return f"index-bundles/{hashlib.sha256(index.encode()).hexdigest()}.bundle"


def step(job: str, name: str) -> dict:
    steps = yaml.safe_load(RELEASE.read_text())["jobs"][job]["steps"]
    return next(step for step in steps if step.get("name") == name)


class ReleasePushTest(unittest.TestCase):
    def setUp(self) -> None:
        self.assertIsNotNone(REAL_GIT)
        self.tmp = Path(tempfile.mkdtemp(prefix="release-push-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.env = {
            "PATH": os.environ["PATH"],
            "HOME": str(self.tmp),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": str(ROOT / "tests" / "gitconfig"),
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "LC_ALL": "C",
        }
        # base64 without GNU's -w0 on macOS.
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        shim = self.bin / "base64"
        shim.write_text(
            "#!/bin/sh\nexec python3 -c 'import base64, sys; sys.stdout.write(base64.b64encode(sys.stdin.buffer.read()).decode())'\n"
        )
        shim.chmod(0o755)
        self.env["PATH"] = f"{self.bin}{os.pathsep}{self.env['PATH']}"

        self.origin = self.tmp / "origin.git"
        self.git("init", "-q", "--bare", "-b", "main", str(self.origin))
        self.other = self.tmp / "other"
        self.git("clone", "-q", str(self.origin), str(self.other))
        self.files(
            self.other,
            {
                "index.json": json.dumps({"index_version": 39}) + "\n",
                "index.json.bundle": "signed index 39\n",
                "tools/legacy_placeholder_bundles.txt": "",
                "packages/zlib.json": '{"name": "zlib"}\n',
                "artifacts/zlib/1.3.1/zlib-1.3.1-1.yurtpkg": "zlib\n",
                OLD_BUNDLE: "signed zlib\n",
                "packages/zstd.json": '{"name": "zstd"}\n',
                "artifacts/zstd/1.5.7/zstd-1.5.7-1.yurtpkg": "zstd\n",
                "README.md": "readme\n",
                "packages/NOTES.txt": "notes\n",
                "packages/tool.json": "executable\n",
            },
        )
        self.git("update-index", "--chmod=+x", "packages/tool.json", cwd=self.other)
        self.git("commit", "-q", "-m", "seed", cwd=self.other)
        self.git("push", "-q", "origin", "HEAD:main", cwd=self.other)
        self.first = self.head()
        self.move_main({"README.md": "readme 2\n"})
        # The sign job's checkout (full history), and what signing leaves in it.
        self.start = self.head()
        self.sign = self.tmp / "sign"
        self.git("clone", "-q", f"file://{self.origin}", str(self.sign))
        self.files(
            self.sign,
            {
                "index.json": INDEX,
                "index.json.bundle": "signed index 40\n",
                named(INDEX): "signed index 40\n",
                NEW_BUNDLE: "signed zstd\n",
                copy_of(METADATA): METADATA,
                OLD_BUNDLE: "re-signed zlib\n",
            },
            add=False,
        )
        self.sign_temp = self.tmp / "sign-temp"
        self.sign_temp.mkdir()
        self.bundle = self.sign_temp / "handover" / "commit.bundle"

    # -- helpers ---------------------------------------------------------------------------

    def git(self, *args: str, cwd: Path | None = None) -> str:
        result = subprocess.run([REAL_GIT, *args], cwd=cwd, env=self.env, check=True, capture_output=True, text=True)
        return result.stdout.strip()

    def head(self) -> str:
        return self.git("--git-dir", str(self.origin), "rev-parse", "main")

    def files(self, repo: Path, files: dict[str, str | None], add: bool = True) -> None:
        for rel, text in files.items():
            path = repo / rel
            if text is None:
                self.git("rm", "-q", rel, cwd=repo)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            if add:
                self.git("add", rel, cwd=repo)

    def move_main(self, files: dict[str, str | None]) -> str:
        """Another writer pushes to main."""
        self.git("pull", "-q", "--ff-only", "origin", "main", cwd=self.other)
        self.files(self.other, files)
        self.git("commit", "-q", "-m", "another writer", cwd=self.other)
        self.git("push", "-q", "origin", "HEAD:main", cwd=self.other)
        return self.head()

    def run_script(self, text: str, env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
        script = self.tmp / "step.sh"
        script.write_text(text)
        # GitHub's shell for `run:` steps.
        return subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)], cwd=cwd, env=env, capture_output=True, text=True
        )

    def commit(self) -> None:
        """The sign job's "Commit the signed index" step."""
        result = self.run_script(
            step("sign", "Commit the signed index")["run"], {**self.env, "RUNNER_TEMP": str(self.sign_temp)}, self.sign
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(self.bundle.is_file())

    def rebundle(self, base: str) -> None:
        """A poisoned sign job: hands over whatever its clone now holds on top of `base`."""
        self.bundle.unlink()
        self.git("bundle", "create", str(self.bundle), "HEAD", f"^{base}", cwd=self.sign)

    def run_push_job(self, start: str | None = None, artifact_id: str = "4242") -> subprocess.CompletedProcess[str]:
        """The push job on a fresh runner: checkout of main, then its four run steps."""
        work = self.tmp / "push"
        if work.exists():
            shutil.rmtree(work)
        checkout_like_actions(self.git, self.origin, work, step("push", "Check out main")["with"], self.head())
        # The archives: neither on disk nor fetched.
        self.assertFalse((work / "artifacts").exists())
        archive = self.git("rev-parse", "main:artifacts/zlib/1.3.1/zlib-1.3.1-1.yurtpkg", cwd=self.origin)
        self.assertIn(archive, missing_objects(self.git, work))
        temp = self.tmp / "push-temp"
        if temp.exists():
            shutil.rmtree(temp)
        (temp / "handover").mkdir(parents=True)
        # The download step: the bundle the sign job uploaded.
        if self.bundle.exists():
            shutil.copy(self.bundle, temp / "handover" / "commit.bundle")
        outputs = temp / "github-output"
        outputs.write_text("")
        # A runner sets no GIT_AUTHOR_* or GIT_COMMITTER_*: the job's own git config names the bot.
        runner = {key: value for key, value in self.env.items() if not key.startswith(("GIT_AUTHOR_", "GIT_COMMITTER_"))}
        base = {**runner, "RUNNER_TEMP": str(temp), "GITHUB_OUTPUT": str(outputs)}
        steps = [
            ("Check the handover", {"ARTIFACT_ID": artifact_id, "START": self.start if start is None else start}),
            ("Verify the commit", {}),
            ("Push to main", {"PUSH_TOKEN": "test-token"}),
        ]
        for name, env in steps:
            result = self.run_script(step("push", name)["run"], {**base, **env}, work)
            if result.returncode != 0:
                return result
        self.assertIn(f"artifact_id={artifact_id}", outputs.read_text())
        return result

    def assert_refused(self, result: subprocess.CompletedProcess[str], message: str) -> None:
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(message, result.stdout + result.stderr)
        self.assertEqual(self.head(), self.main_before)

    def pushed(self) -> str:
        """The commit now on main, checked to be one signed commit on top of the old main."""
        head = self.head()
        self.assertEqual(self.git("--git-dir", str(self.origin), "rev-parse", "main^"), self.main_before)
        changed = self.git("--git-dir", str(self.origin), "diff", "--name-only", "main^", "main").splitlines()
        self.assertEqual(sorted(changed), sorted(["index.json", "index.json.bundle", named(INDEX), copy_of(METADATA), NEW_BUNDLE, OLD_BUNDLE]))
        return head

    # -- the hand-over that is accepted ----------------------------------------------------

    def test_the_signed_commit_is_pushed(self) -> None:
        self.commit()
        self.main_before = self.head()
        result = self.run_push_job()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.pushed()
        # The same tree and message, made again by the push job as the bot.
        for ref in ["HEAD^{tree}", "HEAD^"]:
            self.assertEqual(self.git("rev-parse", ref, cwd=self.sign), self.git("--git-dir", str(self.origin), "rev-parse", ref.replace("HEAD", "main")))
        log = ["log", "-1", "--format=%an <%ae>|%cn <%ce>|%B"]
        self.assertEqual(
            self.git("--git-dir", str(self.origin), *log, "main"),
            "github-actions[bot] <41898282+github-actions[bot]@users.noreply.github.com>|"
            "github-actions[bot] <41898282+github-actions[bot]@users.noreply.github.com>|"
            "chore: sign index.json (index_version 40)",
        )

    def test_a_nested_archive_bundle_is_pushed(self) -> None:
        self.files(self.sign, {"artifacts/a/b/c/x.yurtpkg.bundle": "signed x\n"}, add=False)
        self.commit()
        self.main_before = self.head()
        result = self.run_push_job()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_main_that_moved_elsewhere_is_rebased_onto(self) -> None:
        self.commit()
        self.main_before = self.move_main({"README.md": "readme 3\n", "docs/notes.md": "notes\n"})
        result = self.run_push_job()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.pushed()

    def test_a_main_that_moved_signed_paths_is_not_pushed_to(self) -> None:
        for path in ["index.json", OLD_BUNDLE, "packages/zstd.json", "tools/legacy_placeholder_bundles.txt"]:
            with self.subTest(path=path):
                self.setUp()
                self.commit()
                self.main_before = self.move_main({path: f"moved {path}\n"})
                self.assert_refused(self.run_push_job(), "main changed signed paths since")

    def test_a_file_that_is_no_copy_of_main_s_metadata_is_refused(self) -> None:
        for extra in [
            {copy_of("poisoned\n"): "poisoned\n"},  # its own hash, but no package's metadata
            {copy_of("notes\n"): "notes\n"},  # a file under packages/, but no metadata
            {copy_of("executable\n"): "executable\n"},  # not a regular file on main
            {copy_of("other\n"): METADATA},  # another hash's name
            {copy_of(METADATA).replace("by-hash/", "by-hash/x/"): METADATA},
        ]:
            with self.subTest(extra=extra):
                self.setUp()
                self.commit()
                self.files(self.sign, extra)
                self.git("commit", "-q", "--amend", "--no-edit", cwd=self.sign)
                self.rebundle(self.start)
                self.main_before = self.head()
                self.assert_refused(self.run_push_job(), "is not a copy of")

    def test_an_index_bundle_that_is_not_the_new_index_s_is_refused(self) -> None:
        for extra in [
            {named("other\n"): "signed index 40\n"},  # another index's name
            {named(INDEX): "signed index 39\n"},  # not what index.json.bundle holds
            {named(INDEX).replace("index-bundles/", "index-bundles/x/"): "signed index 40\n"},
            {"index-bundles/notes.txt": "notes\n"},
        ]:
            with self.subTest(extra=extra):
                self.setUp()
                self.commit()
                self.files(self.sign, extra)
                self.git("commit", "-q", "--amend", "--no-edit", cwd=self.sign)
                self.rebundle(self.start)
                self.main_before = self.head()
                self.assert_refused(self.run_push_job(), "is not the new index's bundle, named by the index's hash")

    def test_an_index_bundle_on_main_is_never_changed(self) -> None:
        self.move_main({named("old\n"): "signed old\n"})
        for text in ["changed\n", None]:
            with self.subTest(text=text):
                start = self.head()
                self.git("fetch", "-q", "origin", cwd=self.sign)
                self.git("reset", "-q", "--hard", "origin/main", cwd=self.sign)
                self.files(self.sign, {named("old\n"): text})
                self.git("commit", "-q", "-m", "chore: sign index.json (index_version 40)", cwd=self.sign)
                self.bundle.parent.mkdir(exist_ok=True)
                self.bundle.touch()
                self.rebundle(start)
                self.main_before = start
                self.assert_refused(self.run_push_job(start), "the commit may change only")

    def test_the_sign_job_commits_no_other_file_beside_the_index_bundle(self) -> None:
        self.files(self.sign, {"index-bundles/notes.bundle": "notes\n"}, add=False)
        with self.assertRaisesRegex(AssertionError, "unexpected changes:\nA  index-bundles/notes.bundle"):
            self.commit()

    def test_the_sign_job_commits_no_other_file_beside_the_copies(self) -> None:
        self.files(self.sign, {"packages/by-hash/notes.json": "notes\n"}, add=False)
        with self.assertRaisesRegex(AssertionError, "unexpected changes:\nA  packages/by-hash/notes.json"):
            self.commit()

    # -- what a poisoned sign job could hand over --------------------------------------------

    def test_an_extra_path_is_refused(self) -> None:
        for extra in [
            {"README.md": "poisoned\n"},
            {".github/workflows/release.yml": "name: x\n"},
            {"tools/repo_signing.py": "poisoned\n"},
            {"packages/zstd.json": "{}\n"},
            {"artifacts/zstd/1.5.7/zstd-1.5.7-1.yurtpkg": "poisoned\n"},
            {"artifacts/zstd/1.5.7/new.yurtpkg.bundle.txt": "x\n"},
            {"index.json.bundle.bak": "x\n"},
            {OLD_BUNDLE: None},
        ]:
            with self.subTest(extra=extra):
                self.setUp()
                self.commit()
                self.files(self.sign, extra)
                self.git("commit", "-q", "--amend", "--no-edit", cwd=self.sign)
                self.rebundle(self.start)
                self.main_before = self.head()
                self.assert_refused(self.run_push_job(), "the commit may change only")

    def test_a_symlink_bundle_is_refused(self) -> None:
        self.commit()
        link = self.sign / NEW_BUNDLE
        link.unlink()
        link.symlink_to("../../../README.md")
        self.git("add", NEW_BUNDLE, cwd=self.sign)
        self.git("commit", "-q", "--amend", "--no-edit", cwd=self.sign)
        self.rebundle(self.start)
        self.main_before = self.head()
        self.assert_refused(self.run_push_job(), "is not a regular file")

    def test_an_executable_bundle_is_refused(self) -> None:
        self.commit()
        (self.sign / NEW_BUNDLE).chmod(0o755)
        self.git("add", NEW_BUNDLE, cwd=self.sign)
        self.git("commit", "-q", "--amend", "--no-edit", cwd=self.sign)
        self.rebundle(self.start)
        self.main_before = self.head()
        self.assert_refused(self.run_push_job(), "is not a regular file")

    def test_another_commit_message_is_refused(self) -> None:
        for message in ["chore: sign index.json (index_version 40) [skip ci]", "chore: sign index.json (index_version 40)\n\n[skip ci]", "::stop-commands::x"]:
            with self.subTest(message=message):
                self.setUp()
                self.commit()
                self.git("commit", "-q", "--amend", "-m", message, cwd=self.sign)
                self.rebundle(self.start)
                self.main_before = self.head()
                self.assert_refused(self.run_push_job(), "commit message is not the sign job's")

    def test_a_second_commit_is_refused(self) -> None:
        self.commit()
        self.files(self.sign, {"index.json.bundle": "signed again\n"})
        self.git("commit", "-q", "-m", "second", cwd=self.sign)
        self.rebundle(self.start)
        self.main_before = self.head()
        self.assert_refused(self.run_push_job(), "the hand-over must be one commit on")

    def test_a_different_base_is_refused(self) -> None:
        self.commit()
        self.main_before = self.head()
        # The sign job names an older main commit as its start.
        self.assert_refused(self.run_push_job(start=self.first), "the hand-over must be one commit on")

    def test_a_start_off_main_is_refused(self) -> None:
        # A commit main never had, and the signed commit on top of it.
        self.git("commit", "-q", "--allow-empty", "-m", "off main", cwd=self.sign)
        off_main = self.git("rev-parse", "HEAD", cwd=self.sign)
        self.commit()
        self.main_before = self.head()
        self.assert_refused(self.run_push_job(start=off_main), "is not on main")

    def test_a_malformed_handover_is_refused(self) -> None:
        self.commit()
        self.main_before = self.head()
        self.assert_refused(self.run_push_job(artifact_id="12 34"), "artifact id is not all digits")
        self.assert_refused(self.run_push_job(start="main"), "start is not a commit id")
        self.bundle.unlink()
        self.assert_refused(self.run_push_job(), "no commit bundle was handed over")


if __name__ == "__main__":
    unittest.main()
