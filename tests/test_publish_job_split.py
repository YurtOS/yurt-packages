"""Publish Package runs as six jobs with least-privilege tokens.

`build` runs the port's build with a read-only token and a GITHUB_TOKEN that cannot write, and
hands over only the archive. `test` (test-packages.yml) uses the archive in a sandbox. `publish` runs on a fresh runner, runs no port or build code, checks
the archive as data, commits only that package's files, and hands over only a bundle of that
commit. `sources` makes the copyleft packages' source archives with a read-only token;
`source-release` publishes them, and runs only gh. `push`, on another fresh runner, runs nothing but git: it verifies the commit and holds
the push token in its last step only, minted by the step right before it from the writer app's
key in the main-writer environment. This file pins those properties, and runs the publish job's archive check against
local fixtures.
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

try:
    import yaml
except ImportError as error:  # fail loudly: the workflow tests must never be skipped
    raise ImportError("PyYAML is required for the workflow tests: pip install pyyaml==6.0.2") from error

ROOT = Path(__file__).resolve().parent.parent
PUBLISH = ROOT / ".github" / "workflows" / "publish-package.yml"


def load() -> dict:
    return yaml.safe_load(PUBLISH.read_text())


class JobSplitTest(unittest.TestCase):
    def setUp(self) -> None:
        self.wf = load()
        self.plan = self.wf["jobs"]["plan"]
        self.build = self.wf["jobs"]["build"]
        self.collect = self.wf["jobs"]["collect"]
        self.publish = self.wf["jobs"]["publish"]
        self.sources = self.wf["jobs"]["sources"]
        self.source_release = self.wf["jobs"]["source-release"]
        self.push = self.wf["jobs"]["push"]

    def names(self, job: dict) -> list[str]:
        return [step.get("name") for step in job["steps"]]

    def test_the_jobs_and_their_order(self) -> None:
        self.assertEqual(list(self.wf["jobs"]), ["plan", "build", "collect", "test", "publish", "sources", "source-release", "push"])
        self.assertEqual(self.build["needs"], "plan")
        # A failed or skipped build skips collect, and with it the rest.
        self.assertEqual(self.collect["needs"], ["plan", "build"])
        for job in (self.build, self.collect):
            self.assertNotIn("if", job)
        self.assertEqual(self.publish["needs"], ["plan", "collect", "test"])
        # No condition of its own: a failed or skipped test skips publish, and with it the rest.
        self.assertNotIn("if", self.publish)
        self.assertEqual(self.sources["needs"], ["plan", "collect", "publish"])
        self.assertEqual(self.source_release["needs"], "sources")
        # No push without the source: a failed or skipped source-release skips the push job.
        self.assertEqual(self.push["needs"], ["plan", "collect", "publish", "source-release"])
        self.assertNotIn("if", self.source_release)
        # Nothing to push when the publish job committed nothing.
        for job in (self.sources, self.push):
            self.assertEqual(job["if"], "${{ needs.publish.outputs.commit_artifact_id != '' }}")
        for job in self.wf["jobs"].values():
            self.assertNotIn("continue-on-error", yaml.safe_dump(job))

    def test_the_table_of_sources_is_checked_before_the_build(self) -> None:
        names = self.names(self.plan)
        check = names.index("The table of source archives matches the recipes")
        self.assertIn("source_archives.py check --ports yurt-ports $PACKAGES", self.plan["steps"][check]["run"])
        self.assertGreater(check, names.index("The yurt-ports commit is on main"))

    def test_only_the_source_release_step_gets_the_token_that_can_write(self) -> None:
        # The job checks out nothing and runs nothing but gh.
        uses = [step["uses"].split("@")[0] for step in self.source_release["steps"] if "uses" in step]
        self.assertEqual(uses, ["actions/download-artifact"])
        last = self.source_release["steps"][-1]
        self.assertEqual(last["if"], "${{ !inputs.dry_run }}")
        self.assertEqual(last["env"]["GH_TOKEN"], "${{ github.token }}")
        self.assertEqual(PUBLISH.read_text().count("github.token"), 1)
        self.assertNotIn("secrets.", yaml.safe_dump(self.source_release))
        self.assertIn("--latest=false", last["run"])

    def test_the_built_archives_are_tested_before_they_are_published(self) -> None:
        test = self.wf["jobs"]["test"]
        self.assertEqual(set(test), {"needs", "permissions", "strategy", "uses", "with", "secrets"})
        self.assertEqual(test["needs"], ["plan", "collect"])
        self.assertEqual(test["permissions"], {})
        self.assertEqual(test["uses"], "./.github/workflows/test-packages.yml")
        # The same packages, commits and artifact that the publish job reads.
        self.assertEqual(test["with"], {
            "packages": "${{ needs.plan.outputs.packages }}",
            "check": "${{ matrix.packages }}",
            "ports_sha": "${{ needs.plan.outputs.ports_sha }}",
            "pkg_sha": "${{ needs.plan.outputs.pkg_sha }}",
            "artifact_id": "${{ needs.collect.outputs.artifact_id }}",
        })
        self.assertEqual(test["secrets"], {"PACKAGE_READ_TOKEN": "${{ secrets.PACKAGE_READ_TOKEN }}"})

    def test_the_test_job_uses_the_packages_without_a_token(self) -> None:
        wf = yaml.safe_load((PUBLISH.parent / "test-packages.yml").read_text())
        # Only another workflow starts it (`on` is YAML's True).
        self.assertEqual(list(wf[True]), ["workflow_call"])
        self.assertEqual(wf["permissions"], {})
        self.assertEqual(list(wf["jobs"]), ["test"])
        job = wf["jobs"]["test"]
        self.assertFalse({"permissions", "environment", "continue-on-error", "if", "env"} & set(job))
        for step in job["steps"]:
            self.assertFalse({"continue-on-error", "if"} & set(step), step["name"])
            if step.get("uses", "").startswith("actions/checkout@"):
                self.assertIs(step["with"]["persist-credentials"], False)
        # Both commits come from the plan job. Nothing of them runs, with the token or without,
        # before they are found on main.
        names = [step["name"] for step in job["steps"]]
        self.assertEqual(names[:4], [
            "Check out yurt-ports", "Check out yurt-pkg", "Both commits are on main",
            "Install the pinned Yurt CLI and slim image",
        ])
        on_main = job["steps"][2]
        self.assertIn("for repo in yurt-ports yurt-pkg; do", on_main["run"])
        self.assertIn('git -C "$repo" merge-base --is-ancestor HEAD origin/main', on_main["run"])
        self.assertNotIn("env", on_main)
        for step in job["steps"][:2]:
            self.assertEqual(step["with"]["fetch-depth"], 0)
        # The read token fetches private sources and releases; the steps after that have none.
        with_token = [step["name"] for step in job["steps"] if "secrets." in yaml.safe_dump(step)]
        self.assertEqual(
            with_token, ["Check out yurt-ports", "Check out yurt-pkg", "Install the pinned Yurt CLI and slim image"]
        )
        last = job["steps"][-1]
        self.assertEqual(last["name"], "Use the packages in a sandbox")
        self.assertIn('yurt-ports/scripts/test-built-packages.sh "$RUNNER_TEMP/package" $PACKAGES', last["run"])
        # All are installed; the script uses only the ones in CHECK.
        self.assertEqual(last["env"]["PACKAGES"], "${{ inputs.packages }}")
        self.assertEqual(last["env"]["CHECK"], "${{ inputs.check }}")
        self.assertNotIn("TOKEN", yaml.safe_dump(last))

    def test_the_build_job_checks_out_only_what_it_reads(self) -> None:
        # publish_policy.py check reads packages/<name>.json; reference_lapack_pin.py stage, for
        # the Python set, also the pin and the pinned archive. A path a job reads from
        # yurt-packages outside these directories is not there.
        checkout = next(step for step in self.plan["steps"] if step.get("name") == "Check out yurt-packages")
        self.assertEqual(checkout["with"]["sparse-checkout"].splitlines(), ["packages", "tools"])
        checkout = next(step for step in self.build["steps"] if step.get("name") == "Check out yurt-packages")
        self.assertEqual(set(checkout["with"]), {"path", "persist-credentials", "sparse-checkout"})
        self.assertEqual(
            checkout["with"]["sparse-checkout"].splitlines(),
            ["packages", "pins", "tools", "artifacts/reference-lapack"],
        )
        # Every build job runs build_number.py.
        self.assertNotIn("if", checkout)
        scripts = "\n".join(step.get("run", "") for step in self.build["steps"])
        self.assertEqual(
            sorted(set(re.findall(r"yurt-packages/[\w./-]+", scripts))),
            ["yurt-packages/tools/build_number.py", "yurt-packages/tools/reference_lapack_pin.py"],
        )
        lapack = next(step for step in self.build["steps"] if "reference_lapack_pin.py stage" in step.get("run", ""))
        self.assertEqual(lapack["if"], "matrix.package == 'python-set'")

    def test_the_publish_job_checks_out_every_archive(self) -> None:
        # publish_policy.py readable opens every archive that is not yanked.
        checkout = next(step for step in self.publish["steps"] if step.get("name") == "Check out yurt-packages")
        self.assertEqual(checkout["with"], {"path": "yurt-packages", "persist-credentials": False})

    def test_only_the_source_release_job_s_token_can_write(self) -> None:
        self.assertEqual(self.wf["permissions"], {})
        self.assertEqual(self.build["permissions"], {"contents": "read"})
        self.assertEqual(self.publish["permissions"], {"contents": "read"})
        self.assertEqual(self.sources["permissions"], {"contents": "read"})
        self.assertEqual(self.source_release["permissions"], {"contents": "write"})
        self.assertEqual(self.push["permissions"], {"contents": "read"})

    def test_the_push_token_is_in_the_last_push_step_only(self) -> None:
        text = PUBLISH.read_text()
        self.assertNotIn("PACKAGE_PUBLISH_TOKEN", text)
        # The writer key: read once, by the mint step, the push job's next-to-last step.
        self.assertEqual(text.count("secrets.WRITER_APP_CLIENT_ID"), 1)
        self.assertEqual(text.count("secrets.WRITER_APP_PRIVATE_KEY"), 1)
        mint = self.push["steps"][-2]
        self.assertEqual(mint["name"], "Mint the push token")
        self.assertEqual(mint["id"], "writer")
        self.assertEqual(mint["if"], "${{ !inputs.dry_run }}")
        self.assertTrue(mint["uses"].startswith("actions/create-github-app-token@"))
        self.assertEqual(
            mint["with"],
            {
                "client-id": "${{ secrets.WRITER_APP_CLIENT_ID }}",
                "private-key": "${{ secrets.WRITER_APP_PRIVATE_KEY }}",
                "repositories": "yurt-packages",
                "permission-contents": "write",
            },
        )
        # The token it mints: read once, by the last step.
        self.assertEqual(text.count("steps.writer"), 1)
        last = self.push["steps"][-1]
        self.assertEqual(last["name"], "Push to main")
        self.assertEqual(last["if"], mint["if"])
        self.assertEqual(last["env"], {"PUSH_TOKEN": "${{ steps.writer.outputs.token }}"})
        for job in (self.build, self.publish, self.sources, self.source_release):
            self.assertNotIn("WRITER_APP", yaml.safe_dump(job))
            self.assertNotIn("steps.writer", yaml.safe_dump(job))

    def test_only_the_push_job_has_an_environment(self) -> None:
        # main-writer allows main only; a dry run (any branch) gets no environment, a real
        # publish (main only, checked by the push job's first step) gets main-writer.
        self.assertEqual(self.push["environment"], "${{ !inputs.dry_run && 'main-writer' || '' }}")
        self.assertNotIn("environment", self.build)
        self.assertNotIn("environment", self.publish)
        self.assertNotIn("environment", self.sources)
        self.assertNotIn("environment", self.source_release)
        self.assertNotIn("main-writer", yaml.safe_dump(self.build) + yaml.safe_dump(self.publish))

    def test_the_push_job_runs_nothing_but_git(self) -> None:
        # No cargo, no toolchain, no code from any checkout: the job that holds the token runs
        # only the workflow's own shell and git on a credential-less checkout of this run's commit.
        uses = sorted({step["uses"].split("@")[0] for step in self.push["steps"] if "uses" in step})
        self.assertEqual(uses, ["actions/checkout", "actions/create-github-app-token", "actions/download-artifact"])
        dumped = yaml.safe_dump(self.push)
        for foreign in ["cargo", "python", "yurt-pkg", "yurt-ports", "rust-toolchain", "setup-", "GITHUB_PATH", "GITHUB_ENV"]:
            self.assertNotIn(foreign, dumped, foreign)
        checkouts = [step for step in self.push["steps"] if step.get("uses", "").startswith("actions/checkout@")]
        self.assertEqual(len(checkouts), 1)
        self.assertEqual(
            checkouts[0]["with"], {"path": "yurt-packages", "persist-credentials": False, "sparse-checkout": "packages"}
        )
        self.assertEqual(self.push["steps"][0]["name"], "Runs on main only")

    def test_the_publish_job_hands_over_only_a_bundle_of_its_commit(self) -> None:
        commit = next(step for step in self.publish["steps"] if step.get("name") == "Commit repository update")
        self.assertEqual(commit["id"], "commit")
        self.assertIn('git bundle create "$RUNNER_TEMP/handover/commit.bundle"', commit["run"])
        self.assertIn('echo "committed=true" >> "$GITHUB_OUTPUT"', commit["run"])
        upload = next(step for step in self.publish["steps"] if step.get("name") == "Upload the commit")
        self.assertEqual(upload["if"], "${{ steps.commit.outputs.committed == 'true' }}")
        self.assertEqual(upload["with"]["path"], "${{ runner.temp }}/handover/commit.bundle")
        self.assertEqual(upload["with"]["if-no-files-found"], "error")
        self.assertEqual(self.publish["outputs"], {"commit_artifact_id": "${{ steps.upload-commit.outputs.artifact-id }}"})
        names = self.names(self.push)
        ids = self.push["steps"][names.index("Check the handover")]
        self.assertEqual(ids["env"], {"ARTIFACT_ID": "${{ needs.publish.outputs.commit_artifact_id }}"})
        self.assertIn('[[ "$ARTIFACT_ID" =~ ^[0-9]+$ ]]', ids["run"])
        download = self.push["steps"][names.index("Download the commit")]
        self.assertEqual(download["with"]["artifact-ids"], "${{ steps.handover.outputs.artifact_id }}")
        order = ["Check out yurt-packages", "Check the handover", "Download the commit", "Verify the commit", "Push to main"]
        self.assertEqual([n for n in names if n in order], order)

    def test_the_build_job_reads_with_the_read_token_only(self) -> None:
        dumped = yaml.safe_dump(self.build)
        secrets = set(re.findall(r"secrets\.([A-Za-z0-9_]+)", dumped))
        self.assertEqual(secrets, {"PACKAGE_READ_TOKEN"})

    def test_the_publish_job_runs_no_build_code(self) -> None:
        uses = sorted({step["uses"].split("@")[0] for step in self.publish["steps"] if "uses" in step})
        self.assertEqual(uses, ["actions/checkout", "actions/download-artifact", "actions/upload-artifact", "dtolnay/rust-toolchain"])
        dumped = yaml.safe_dump(self.publish)
        for build_only in ["package.sh", "port-cache.sh", "install-yurt-sdk", "rust-cache", "curl ", "setup-"]:
            self.assertNotIn(build_only, dumped, build_only)

    def test_every_action_is_pinned_by_sha_with_its_version_in_a_comment(self) -> None:
        # A tag or branch can move; a SHA cannot. The comment names the version the SHA is.
        # This repository's own workflow runs at the commit of the one that calls it.
        text = PUBLISH.read_text() + (PUBLISH.parent / "test-packages.yml").read_text()
        lines = [line for line in text.splitlines() if re.match(r"^\s*(-\s+)?uses: (?!\./)", line)]
        self.assertTrue(lines)
        for line in lines:
            with self.subTest(line=line.strip()):
                self.assertRegex(line, r"uses: \S+@[0-9a-f]{40} # v?\d+(\.\d+)*$")

    def test_the_sha_pinned_rust_toolchain_names_its_toolchain(self) -> None:
        # dtolnay/rust-toolchain reads the toolchain from the ref name; a SHA ref names none.
        for job in (self.build, self.publish):
            step = next(s for s in job["steps"] if s.get("uses", "").startswith("dtolnay/rust-toolchain@"))
            self.assertEqual(step["with"]["toolchain"], "1.97.1")

    def test_no_rust_cache_reaches_the_publish_job(self) -> None:
        cache = next(step for step in self.build["steps"] if step.get("uses", "").startswith("Swatinem/rust-cache@"))
        self.assertEqual(cache["with"], {"shared-key": "publish-package-build"})

    def test_the_archive_is_handed_over_with_its_hash(self) -> None:
        self.assertEqual(
            self.plan["outputs"],
            {
                "units": "${{ steps.units.outputs.units }}",
                "packages": "${{ env.PACKAGES }}",
                "ports_sha": "${{ steps.ports.outputs.sha }}",
                "pkg_sha": "${{ steps.pkg.outputs.sha }}",
                "releases": "${{ steps.release.outputs.releases }}",
            },
        )
        # The jobs of a matrix share one set of outputs, so the build job has none.
        self.assertNotIn("outputs", self.build)
        self.assertEqual(
            self.collect["outputs"],
            {
                "sha256s": "${{ steps.archive.outputs.sha256s }}",
                "artifact_id": "${{ steps.upload.outputs.artifact-id }}",
            },
        )
        upload = next(step for step in self.collect["steps"] if step.get("uses", "").startswith("actions/upload-artifact@"))
        download = next(step for step in self.publish["steps"] if step.get("uses", "").startswith("actions/download-artifact@"))
        self.assertEqual(upload["id"], "upload")
        self.assertEqual(download["with"]["artifact-ids"], "${{ steps.ids.outputs.artifact_id }}")
        ids = next(step for step in self.publish["steps"] if step.get("name") == "Check the artifact id")
        self.assertEqual(ids["env"], {"ARTIFACT_ID": "${{ needs.collect.outputs.artifact_id }}"})
        self.assertIn('[[ "$ARTIFACT_ID" =~ ^[0-9]+$ ]]', ids["run"])
        check = next(step for step in self.publish["steps"] if step.get("name") == "Check the archives")
        self.assertEqual(
            check["env"],
            {"SHA256S": "${{ needs.collect.outputs.sha256s }}", "PORTS_SHA": "${{ needs.plan.outputs.ports_sha }}"},
        )
        names = self.names(self.publish)
        self.assertLess(names.index("Check the archives"), names.index("Publish package metadata"))
        metadata = next(step for step in self.publish["steps"] if step.get("name") == "Publish package metadata")
        self.assertEqual(metadata["env"], {"ARCHIVES": "${{ steps.archive.outputs.archives }}"})

    def test_the_publish_job_reads_the_manifest_at_the_built_commit(self) -> None:
        checkout = next(step for step in self.publish["steps"] if step.get("name") == "Check out yurt-ports")
        self.assertEqual(checkout["with"]["ref"], "${{ needs.plan.outputs.ports_sha }}")
        names = self.names(self.publish)
        self.assertLess(names.index("The yurt-ports commit is on main"), names.index("Publish package metadata"))

    def test_the_publish_job_uses_the_yurt_pkg_commit_the_build_used(self) -> None:
        # Recorded straight after the plan job's checkout; the build job checks out the same.
        built = next(step for step in self.build["steps"] if step.get("name") == "Check out yurt-pkg")
        self.assertEqual(built["with"]["ref"], "${{ needs.plan.outputs.pkg_sha }}")
        names = self.names(self.plan)
        record = self.plan["steps"][names.index("Check out yurt-pkg") + 1]
        self.assertEqual(record["id"], "pkg")
        self.assertIn('echo "sha=$(git -C yurt-pkg rev-parse HEAD)" >> "$GITHUB_OUTPUT"', record["run"])
        checkout = next(step for step in self.publish["steps"] if step.get("name") == "Check out yurt-pkg")
        self.assertEqual(checkout["with"]["ref"], "${{ needs.plan.outputs.pkg_sha }}")
        check = next(step for step in self.publish["steps"] if step.get("name") == "The plan's commits are well-formed")
        self.assertEqual(check["env"]["PKG_SHA"], "${{ needs.plan.outputs.pkg_sha }}")
        self.assertIn('[[ "$PKG_SHA" =~ ^[0-9a-f]{40}$ ]]', check["run"])
        names = self.names(self.publish)
        self.assertLess(names.index("The plan's commits are well-formed"), names.index("Check out yurt-pkg"))

    def test_the_publish_job_runs_yurt_pkg_only_from_main(self) -> None:
        # Another job's output is not taken on trust: pkg_sha must be on yurt-pkg main before any
        # yurt-repo-ci code runs, and that code builds from the committed lock.
        names = self.names(self.publish)
        checkout = self.publish["steps"][names.index("Check out yurt-pkg")]
        self.assertEqual(checkout["with"]["fetch-depth"], 0)
        on_main = self.publish["steps"][names.index("The yurt-pkg commit is on main")]
        self.assertEqual(on_main["working-directory"], "yurt-pkg")
        self.assertIn("git merge-base --is-ancestor HEAD origin/main", on_main["run"])
        self.assertLess(names.index("Check out yurt-pkg"), names.index("The yurt-pkg commit is on main"))
        cargo = [i for i, step in enumerate(self.publish["steps"]) if "cargo run" in step.get("run", "")]
        self.assertGreaterEqual(len(cargo), 2)
        for i in cargo:
            self.assertLess(names.index("The yurt-pkg commit is on main"), i)
            self.assertIn("cargo run --locked ", self.publish["steps"][i]["run"])

    def test_the_publish_job_builds_the_requested_ports_commit(self) -> None:
        check = next(step for step in self.publish["steps"] if step.get("name") == "The plan's commits are well-formed")
        self.assertEqual(check["env"]["REQUESTED_PORTS_SHA"], "${{ inputs.ports_sha }}")
        self.assertIn('[[ -z "$REQUESTED_PORTS_SHA" || "$PORTS_SHA" = "$REQUESTED_PORTS_SHA" ]]', check["run"])

    def test_the_build_job_records_the_release_before_building(self) -> None:
        # The push job pins each archive's path to the version and build that the plan
        # computes before any build code runs, for every package the input names.
        names = self.names(self.plan)
        record = self.plan["steps"][names.index("Record the release")]
        self.assertEqual(record["id"], "release")
        self.assertNotIn("env", record)
        self.assertIn("build_number.py next --repo-root yurt-packages --ports yurt-ports $PACKAGES", record["run"])
        self.assertGreater(names.index("Record the release"), names.index("The yurt-ports commit is on main"))
        self.assertLess(names.index("Record the release"), names.index("Check out yurt-pkg"))

    def test_a_dry_run_never_takes_the_publish_group(self) -> None:
        # A group holds one pending run: a dry run in the shared group would replace a
        # waiting real publish (or rustup-dist publish), and a long build would hold it.
        # Each dry run gets a group of its own.
        self.assertEqual(
            self.wf["concurrency"],
            {
                "group": "${{ inputs.dry_run && format('publish-package-dry-run-{0}', github.run_id) || 'publish-package' }}",
                "cancel-in-progress": False,
            },
        )

    def test_the_commit_allows_only_the_package_s_two_paths(self) -> None:
        commit = next(step for step in self.publish["steps"] if step.get("name") == "Commit repository update")
        self.assertEqual(commit["env"], {"ARCHIVES": "${{ steps.archive.outputs.archives }}"})
        run = commit["run"]
        self.assertLess(run.index('allowed="$('), run.index("git commit"))

    def test_every_job_refuses_a_real_publish_off_main(self) -> None:
        for name, job in self.wf["jobs"].items():
            if name in ("build", "collect", "test"):  # They publish nothing, and run only after plan.
                continue
            step = job["steps"][0]
            self.assertEqual(step["name"], "Runs on main only")
            self.assertEqual(step["env"], {"REF": "${{ github.ref }}", "DRY_RUN": "${{ inputs.dry_run }}"})
            self.assertIn('[ "$REF" = refs/heads/main ] || [ "$DRY_RUN" = true ]', step["run"])

    def test_a_dry_run_is_an_input_that_defaults_off(self) -> None:
        trigger = self.wf.get("on", self.wf.get(True))
        dry = trigger["workflow_dispatch"]["inputs"]["dry_run"]
        self.assertEqual((dry["type"], dry["default"], dry["required"]), ("boolean", False, False))

    def test_yurt_greet_is_gone(self) -> None:
        self.assertNotIn("yurt-greet", PUBLISH.read_text())


class CheckArchiveTest(unittest.TestCase):
    """The publish job's "Check the archives" step, run with bash against local fixtures."""

    def setUp(self) -> None:
        steps = load()["jobs"]["publish"]["steps"]
        self.script = next(step for step in steps if step.get("name") == "Check the archives")["run"]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.work = self.tmp / "work"
        self.package = self.tmp / "runner-temp/package"
        self.package.mkdir(parents=True)
        self.shas = {}
        for name, version in [("zstd", "1.5.7"), ("zlib", "1.3.1")]:
            manifest = self.work / f"yurt-ports/ports/{name}/yurt-pack.toml"
            manifest.parent.mkdir(parents=True)
            manifest.write_text(f'name = "{name}"\nversion = "{version}"\nbuild = "1"\n')
            data = f"{name} archive bytes".encode()
            (self.package / f"{name}-{version}-1.yurtpkg").write_bytes(data)
            self.shas[name] = hashlib.sha256(data).hexdigest()
        self.archive = self.package / "zstd-1.5.7-1.yurtpkg"

    def run_check(
        self, packages: str = "zstd zlib", sha256s: str | None = None, ports_sha: str = "a" * 40
    ) -> tuple[int, str, dict[str, str]]:
        script = self.tmp / "step.sh"
        script.write_text(self.script)
        output = self.tmp / "github-output"
        output.write_text("")
        env = {
            "PATH": os.environ["PATH"],
            "RUNNER_TEMP": str(self.tmp / "runner-temp"),
            "GITHUB_OUTPUT": str(output),
            "PACKAGES": packages,
            "SHA256S": " ".join(f"{k}={v}" for k, v in self.shas.items()) if sha256s is None else sha256s,
            "PORTS_SHA": ports_sha,
        }
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)],
            cwd=self.work, env=env, capture_output=True, text=True,
        )
        outputs = dict(line.split("=", 1) for line in output.read_text().splitlines() if "=" in line)
        return result.returncode, result.stdout + result.stderr, outputs

    def test_accepts_the_archives_the_manifests_name(self) -> None:
        code, out, outputs = self.run_check()
        self.assertEqual(code, 0, out)
        self.assertEqual(
            outputs,
            {"archives": "artifacts/zstd/1.5.7/zstd-1.5.7-1.yurtpkg artifacts/zlib/1.3.1/zlib-1.3.1-1.yurtpkg"},
        )

    def test_accepts_one_package(self) -> None:
        (self.package / "zlib-1.3.1-1.yurtpkg").unlink()
        code, out, outputs = self.run_check(packages="zstd")
        self.assertEqual(code, 0, out)
        self.assertEqual(outputs, {"archives": "artifacts/zstd/1.5.7/zstd-1.5.7-1.yurtpkg"})

    def test_refuses_a_hash_mismatch(self) -> None:
        code, out, outputs = self.run_check(sha256s=f"zstd={self.shas['zstd']} zlib={'0' * 64}")
        self.assertNotEqual(code, 0)
        self.assertIn("zlib-1.3.1-1.yurtpkg's sha256 does not match", out)
        self.assertEqual(outputs, {})

    def test_refuses_another_package_s_hash(self) -> None:
        code, out, _ = self.run_check(sha256s=f"zstd={self.shas['zlib']} zlib={self.shas['zlib']}")
        self.assertNotEqual(code, 0)
        self.assertIn("zstd-1.5.7-1.yurtpkg's sha256 does not match", out)

    def test_refuses_a_missing_or_doubled_hash(self) -> None:
        for sha256s in ["", f"zstd={self.shas['zstd']}", f"zstd={self.shas['zstd']} zstd={self.shas['zstd']} zlib={self.shas['zlib']}"]:
            with self.subTest(sha256s=sha256s):
                self.assertNotEqual(self.run_check(sha256s=sha256s)[0], 0)

    def test_refuses_an_extra_file(self) -> None:
        (self.package / ".hidden").write_text("x")
        code, out, _ = self.run_check()
        self.assertNotEqual(code, 0)
        self.assertIn("exactly 2 files", out)

    def test_refuses_a_missing_archive(self) -> None:
        (self.package / "zlib-1.3.1-1.yurtpkg").unlink()
        code, out, _ = self.run_check()
        self.assertNotEqual(code, 0)
        self.assertIn("exactly 2 files", out)

    def test_refuses_a_symlink(self) -> None:
        self.archive.unlink()
        target = self.tmp / "elsewhere"
        target.write_bytes(b"zstd archive bytes")
        self.archive.symlink_to(target)
        code, out, _ = self.run_check()
        self.assertNotEqual(code, 0)
        self.assertIn("no regular file zstd-1.5.7-1.yurtpkg", out)

    def test_refuses_another_name(self) -> None:
        self.archive.rename(self.package / "zstd-1.5.8-1.yurtpkg")
        code, out, _ = self.run_check()
        self.assertNotEqual(code, 0)
        self.assertIn("no regular file zstd-1.5.7-1.yurtpkg", out)

    def test_refuses_a_manifest_for_another_package(self) -> None:
        other = self.work / "yurt-ports/ports/evil/yurt-pack.toml"
        other.parent.mkdir(parents=True)
        other.write_text('name = "zstd"\nversion = "1.5.7"\nbuild = "1"\n')
        code, out, _ = self.run_check(packages="evil zlib", sha256s=f"evil={self.shas['zstd']} zlib={self.shas['zlib']}")
        self.assertNotEqual(code, 0)
        self.assertIn("manifest names zstd", out)

    def test_refuses_an_empty_artifact(self) -> None:
        for archive in self.package.iterdir():
            archive.unlink()
        self.assertNotEqual(self.run_check()[0], 0)

    # reference-lapack's archive must record the yurt-ports commit the publish job checked out.
    def add_reference_lapack(self, recorded: bytes | None) -> None:
        manifest = self.work / "yurt-ports/ports/reference-lapack/yurt-pack.toml"
        manifest.parent.mkdir(parents=True)
        manifest.write_text('name = "reference-lapack"\nversion = "3.12.0"\nbuild = "yurt_0"\n')
        files = {"info/index.json": b"{}", "usr/lib/liblapack.a": b"lapack"}
        if recorded is not None:
            files["usr/share/doc/reference-lapack/yurt-ports-commit"] = recorded
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w") as tar:
            for name, data in files.items():
                member = tarfile.TarInfo(name)
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))
        data = subprocess.run(["zstd", "-q", "-c"], input=raw.getvalue(), check=True, capture_output=True).stdout
        (self.package / "reference-lapack-3.12.0-yurt_0.yurtpkg").write_bytes(data)
        self.shas["reference-lapack"] = hashlib.sha256(data).hexdigest()

    def test_accepts_the_commit_the_publish_job_checked_out(self) -> None:
        self.add_reference_lapack(b"a" * 40 + b"\n")
        code, out, outputs = self.run_check(packages="zstd zlib reference-lapack")
        self.assertEqual(code, 0, out)
        self.assertIn("artifacts/reference-lapack/3.12.0/reference-lapack-3.12.0-yurt_0.yurtpkg", outputs["archives"])

    def test_refuses_another_recorded_commit(self) -> None:
        self.add_reference_lapack(b"b" * 40 + b"\n")
        code, out, outputs = self.run_check(packages="zstd zlib reference-lapack")
        self.assertNotEqual(code, 0)
        self.assertIn(f"records yurt-ports {'b' * 40}, not {'a' * 40}", out)
        self.assertEqual(outputs, {})

    def test_refuses_an_archive_that_records_no_commit(self) -> None:
        self.add_reference_lapack(None)
        code, out, outputs = self.run_check(packages="zstd zlib reference-lapack")
        self.assertNotEqual(code, 0)
        self.assertIn("records no yurt-ports commit", out)
        self.assertEqual(outputs, {})



class SourceReleaseStepTest(unittest.TestCase):
    """The "Publish the source archives" step, run with bash and a stand-in for gh."""

    def run_step(self, *files: str) -> tuple[int, str]:
        steps = load()["jobs"]["source-release"]["steps"]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work = Path(tmp.name)
        (work / "sources").mkdir()
        for name in files:
            (work / "sources" / name).write_text(name)
        gh = work / "bin/gh"
        gh.parent.mkdir()
        gh.write_text('#!/bin/sh\necho "gh $*"\n')
        gh.chmod(0o755)
        env = {
            "PATH": f"{gh.parent}:{os.environ['PATH']}", "RUNNER_TEMP": str(work), "TAG": "gpl-sources-make-1-1",
            "GITHUB_REPOSITORY": "o/r", "GITHUB_SHA": "a" * 40,
        }
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", steps[-1]["run"]],
            env=env, capture_output=True, text=True,
        )
        return result.returncode, result.stdout + result.stderr

    def test_it_publishes_every_archive(self) -> None:
        code, out = self.run_step("notes.md", "a-1-1-source.tar.gz", "b-1-1-source.tar.gz")
        self.assertEqual(code, 0, out)
        self.assertIn("gh release create gpl-sources-make-1-1 --repo o/r --target " + "a" * 40, out)
        self.assertIn("-- a-1-1-source.tar.gz b-1-1-source.tar.gz", out)

    def test_no_archive_means_no_release(self) -> None:
        code, out = self.run_step("notes.md")
        self.assertEqual(code, 0, out)
        self.assertNotIn("gh ", out)


class BuildPackageStepTest(unittest.TestCase):
    """The build job's "Build package artifact" step records reference-lapack's yurt-ports commit."""

    def run_step(self, stage_files: list[str]) -> tuple[subprocess.CompletedProcess, Path, str]:
        steps = load()["jobs"]["build"]["steps"]
        script = next(step for step in steps if step.get("name") == "Build package artifact")["run"]
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        work = Path(tmp.name)
        scripts = work / "yurt-ports/ports/reference-lapack/scripts"
        scripts.mkdir(parents=True)
        port = "$(dirname \"$0\")/.."
        build = "".join(
            f'mkdir -p "$(dirname "{port}/build/stage/{name}")"; : > "{port}/build/stage/{name}"\n' for name in stage_files
        )
        (scripts / "build.sh").write_text(f"#!/bin/sh\nset -e\n{build}")
        # package.sh only packs (the step built the stage): it keeps what the archive would hold.
        (scripts / "package.sh").write_text(
            f'#!/bin/sh\nset -e\ntest "$YURT_PACKAGE_SKIP_BUILD" = 1\ncp -R "{port}/build/stage" "{port}/packed"\n'
        )
        for name in ("build.sh", "package.sh"):
            (scripts / name).chmod(0o755)
        env = {**os.environ, "GIT_CONFIG_GLOBAL": str(ROOT / "tests" / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1"}
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
        subprocess.run(["git", "init", "-q", "yurt-ports"], cwd=work, env=env, check=True)
        subprocess.run(["git", *identity, "commit", "-q", "--allow-empty", "-m", "x"], cwd=work / "yurt-ports", env=env, check=True)
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=work / "yurt-ports", env=env, check=True, capture_output=True, text=True
        ).stdout.strip()
        (work / "step.sh").write_text(script)
        result = subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(work / "step.sh")],
            cwd=work, env={**env, "PACKAGES": "reference-lapack"}, capture_output=True, text=True,
        )
        packed = work / "yurt-ports/ports/reference-lapack/packed"
        return result, packed, head

    def test_reference_lapack_records_the_commit_before_it_is_packed(self) -> None:
        result, packed, head = self.run_step(["usr/lib/liblapack.a", "usr/include/cblas.h"])
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        recorded = packed / "usr/share/doc/reference-lapack/yurt-ports-commit"
        self.assertEqual(recorded.read_text(), head + "\n")

    def test_reference_lapack_root_layout_stage_is_refused(self) -> None:
        # A build from a yurt-ports commit before #405 leaves lib/ and include/ at the root.
        result, packed, _ = self.run_step(["lib/liblapack.a", "include/cblas.h"])
        output = result.stdout + result.stderr
        self.assertNotEqual(result.returncode, 0, output)
        self.assertIn("::error::reference-lapack's stage has no usr/lib/liblapack.a", output)
        self.assertFalse(packed.exists(), "nothing was packed")


if __name__ == "__main__":
    unittest.main()
