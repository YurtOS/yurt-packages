"""Static checks of .github/workflows/release.yml, and of how publish-package.yml hands over to it.

Clients pin the signer `release.yml@refs/heads/main` (issuer GitHub Actions), so the file
name, the main-only gate and the permissions are part of the contract. What only a hosted
run proves (the Fulcio certificate's identity, the push) is listed in the README.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

try:
    import yaml
except ImportError as error:  # fail loudly: the static checks must never be skipped
    raise ImportError("PyYAML is required for the workflow tests: pip install pyyaml==6.0.2") from error

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / ".github" / "workflows"
RELEASE = WORKFLOWS / "release.yml"
PUBLISH = WORKFLOWS / "publish-package.yml"
PINNED = re.compile(r"^[\w.-]+/[\w.-]+@[0-9a-f]{40}$")


def load(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


# The push job runs only these, in this order: plain git and shell, and three pinned actions.
PUSH_STEPS = [
    ("Check out main", "actions/checkout"),
    ("Check the handover", None),
    ("Download the commit", "actions/download-artifact"),
    ("Verify the commit", None),
    ("Mint the push token", "actions/create-github-app-token"),
    ("Push to main", None),
]
SIGNED_PATHS = "index.json '*.bundle' packages artifacts tools/legacy_placeholder_bundles.txt"


class ReleaseWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.wf = load(RELEASE)
        self.job = self.wf["jobs"]["sign"]
        self.steps = self.job["steps"]
        self.push = self.wf["jobs"]["push"]
        self.push_steps = self.push["steps"]

    def run_text(self) -> str:
        return "\n".join(step.get("run", "") for step in self.steps)

    def step(self, steps: list, name: str) -> dict:
        return next(step for step in steps if step.get("name") == name)

    def test_jobs_are_sign_then_push(self) -> None:
        self.assertEqual(list(self.wf["jobs"]), ["sign", "push"])
        self.assertEqual(self.push["needs"], "sign")

    def test_triggers(self) -> None:
        on = self.wf[True]  # PyYAML reads `on:` as True
        self.assertEqual(
            on,
            {
                "workflow_dispatch": None,
                "workflow_run": {"workflows": ["Publish Package"], "types": ["completed"], "branches": ["main"]},
                # Weekly: the index expires 7 days after signing, and clients reject it 30 days later.
                "schedule": [{"cron": "17 5 * * 1"}],
            },
        )
        names = {load(path)["name"] for path in WORKFLOWS.glob("*.yml")}
        self.assertIn("Publish Package", names)

    def test_job_runs_only_on_main_of_this_repository(self) -> None:
        condition = " ".join(self.job["if"].split())
        for clause in [
            "github.repository == 'YurtOS/yurt-packages'",
            "github.ref == 'refs/heads/main'",
            "github.event.workflow_run.conclusion == 'success'",
            "github.event.workflow_run.head_branch == 'main'",
            "github.event.workflow_run.head_repository.full_name == 'YurtOS/yurt-packages'",
            "github.event_name == 'schedule'",
        ]:
            self.assertIn(clause, condition)
        checkout = self.steps[0]
        self.assertTrue(checkout["uses"].startswith("actions/checkout@"))
        self.assertEqual(checkout["with"], {"ref": "main", "fetch-depth": 0, "persist-credentials": False})

    def test_minimum_permissions(self) -> None:
        self.assertEqual(self.wf["permissions"], {})
        # Neither job token can write: the push uses the writer app's token.
        self.assertEqual(self.job["permissions"], {"contents": "read", "id-token": "write"})
        self.assertEqual(self.push["permissions"], {"contents": "read"})

    def test_the_sign_job_holds_no_write_credential(self) -> None:
        # It runs pip, setup-python and cosign: none of it may see the writer key or token.
        self.assertNotIn("environment", self.job)
        dumped = yaml.safe_dump(self.job)
        for word in ["secrets", "WRITER_APP", "main-writer", "create-github-app-token", "steps.writer", "push origin"]:
            self.assertNotIn(word, dumped)

    def test_the_sign_job_hands_over_one_commit(self) -> None:
        names = [step.get("name") for step in self.steps]
        self.assertEqual(names[-2:], ["Commit the signed index", "Upload the commit"])
        commit = self.steps[-2]["run"]
        self.assertIn('git bundle create "$RUNNER_TEMP/handover/commit.bundle" HEAD^..HEAD', commit)
        upload = self.steps[-1]
        self.assertTrue(upload["uses"].startswith("actions/upload-artifact@"))
        self.assertEqual(upload["id"], "upload-commit")
        self.assertEqual(upload["with"]["path"], "${{ runner.temp }}/handover/commit.bundle")
        self.assertEqual(upload["with"]["if-no-files-found"], "error")
        self.assertEqual(
            self.job["outputs"],
            {
                "start": "${{ steps.plan.outputs.start }}",
                "commit_artifact_id": "${{ steps.upload-commit.outputs.artifact-id }}",
            },
        )
        plan = self.step(self.steps, "Plan the archives to sign")
        self.assertEqual(plan["id"], "plan")
        self.assertIn('echo "start=$(git rev-parse HEAD)" >> "$GITHUB_OUTPUT"', plan["run"])

    def test_the_push_job_runs_only_git_and_the_pinned_actions(self) -> None:
        self.assertEqual([(s.get("name"), s.get("uses", "").split("@")[0] or None) for s in self.push_steps], PUSH_STEPS)
        dumped = yaml.safe_dump(self.push).lower()
        for word in [r"python", r"\bpip3?\b", r"cosign", r"setup-", r"repo_signing", r"\.py\b", r"\.sh\b", r"cache"]:
            self.assertNotRegex(dumped, word)
        checkout = self.push_steps[0]
        self.assertEqual(
            checkout["with"],
            {"ref": "main", "fetch-depth": 0, "persist-credentials": False, "sparse-checkout": "packages\ntools\n"},
        )
        download = self.step(self.push_steps, "Download the commit")
        self.assertEqual(download["with"]["artifact-ids"], "${{ steps.handover.outputs.artifact_id }}")
        handover = self.step(self.push_steps, "Check the handover")
        self.assertEqual(
            handover["env"],
            {
                "ARTIFACT_ID": "${{ needs.sign.outputs.commit_artifact_id }}",
                "START": "${{ needs.sign.outputs.start }}",
            },
        )

    def test_the_writer_key_is_read_only_by_the_mint_step(self) -> None:
        # main-writer (deployment branches: main only) holds the key; the push job runs on main only.
        self.assertEqual(self.push["environment"], "main-writer")
        text = RELEASE.read_text()
        secrets = re.findall(r"(?i)secrets\b\s*(?:\.\s*([A-Za-z0-9_]+))?", text)
        self.assertEqual(sorted(secrets), ["WRITER_APP_CLIENT_ID", "WRITER_APP_PRIVATE_KEY"])
        holders = [step for step in self.push_steps if "secrets" in yaml.safe_dump(step).lower()]
        self.assertEqual(len(holders), 1)
        mint = holders[0]
        self.assertIs(mint, self.push_steps[-2])
        self.assertTrue(mint["uses"].startswith("actions/create-github-app-token@"))
        self.assertEqual(mint["id"], "writer")
        self.assertNotIn("if", mint)
        self.assertEqual(
            mint["with"],
            {
                "client-id": "${{ secrets.WRITER_APP_CLIENT_ID }}",
                "private-key": "${{ secrets.WRITER_APP_PRIVATE_KEY }}",
                "repositories": "yurt-packages",
                "permission-contents": "write",
            },
        )
        for retired in ["PACKAGE_PUBLISH_TOKEN", "RUSTUP_DIST_PUBLISH_TOKEN", "GITHUB_TOKEN", "github.token", "app-id"]:
            self.assertNotIn(retired, text)

    def test_the_token_reaches_only_the_fetch_and_push(self) -> None:
        text = RELEASE.read_text()
        self.assertEqual(text.count("steps.writer"), 1)
        push = self.push_steps[-1]
        self.assertEqual(push["name"], "Push to main")
        self.assertEqual(push["env"], {"PUSH_TOKEN": "${{ steps.writer.outputs.token }}"})
        run = push["run"]
        self.assertNotIn("set -x", run)
        self.assertIn('echo "::add-mask::$auth"', run)
        header = '"http.https://github.com/.extraheader=AUTHORIZATION: basic $auth"'
        # Given per command, never written into .git/config.
        self.assertNotIn("git config --local", run)
        self.assertNotIn("extraheader\" \"", run)
        self.assertEqual(run.count("$auth"), 3)  # masked, the fetch, the push
        self.assertIn(f"git -c {header} fetch origin main", run)
        self.assertIn(f"git -c {header} push origin HEAD:main", run)

    def test_actions_are_pinned_by_sha(self) -> None:
        uses = [step["uses"] for step in self.steps + self.push_steps if "uses" in step]
        self.assertGreaterEqual(len(uses), 7)
        for value in uses:
            self.assertRegex(value, PINNED)

    def test_every_workflow_pins_its_actions_by_sha(self) -> None:
        # A tag can be moved; a commit id cannot. Every workflow, not only this one. A workflow
        # of this repository (./) runs at the commit of the one that calls it.
        paths = sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])
        self.assertGreaterEqual(len(paths), 5)
        for path in paths:
            for name, job in load(path)["jobs"].items():
                for value in [job.get("uses")] + [step.get("uses") for step in job.get("steps", [])]:
                    if value is not None and not value.startswith("./.github/workflows/"):
                        with self.subTest(workflow=path.name, job=name, uses=value):
                            self.assertRegex(value, PINNED)

    def test_the_sign_job_installs_python_packages_only_by_hash(self) -> None:
        # The job holds id-token: write, so a swapped package could sign as this
        # workflow. pip must check every file against a listed sha256 and never
        # build from source; and the bundles CI job installs the same file, so
        # every pull request proves it still installs on the runner.
        expected = "python3 -m pip install --require-hashes --only-binary ':all:' -r tools/release-requirements.txt"
        bundles = load(WORKFLOWS / "ci.yml")["jobs"]["bundles"]["steps"]
        for job, steps in (("sign", self.steps), ("bundles", bundles)):
            installs = [step["run"].strip() for step in steps if re.search(r"\bpip3?\s", step.get("run", ""))]
            with self.subTest(job=job):
                self.assertEqual(installs, [expected])
        lines = (ROOT / "tools" / "release-requirements.txt").read_text().splitlines()
        requirements = [line for line in lines if line and not line.startswith(("#", " "))]
        self.assertEqual(
            [line.split(" ")[0] for line in requirements],
            ["cryptography==50.0.0", "cffi==2.0.0", "pycparser==2.23"],
        )
        for line in lines:
            if line.strip().startswith("--hash="):
                self.assertRegex(line.strip(), r"^--hash=sha256:[0-9a-f]{64}( \\)?$")

    def test_cosign_version_is_pinned(self) -> None:
        installer = next(step for step in self.steps if step.get("uses", "").startswith("sigstore/cosign-installer@"))
        self.assertRegex(installer["with"]["cosign-release"], r"^v\d+\.\d+\.\d+$")

    def test_own_concurrency_group(self) -> None:
        # Sharing publish-package's group would let a waiting Release replace a waiting publish.
        self.assertEqual(self.wf["concurrency"], {"group": "release", "cancel-in-progress": False})

    def test_push_refuses_a_main_that_moved_under_signed_paths(self) -> None:
        run = self.push_steps[-1]["run"]
        order = [
            'start="$(cat "$RUNNER_TEMP/release-start")"',
            "fetch origin main",
            f'git diff --name-only "$start" origin/main -- {SIGNED_PATHS}',
            "exit 1",
            "git rebase origin/main",
            "push origin HEAD:main",
        ]
        positions = [run.index(item) for item in order]
        self.assertEqual(positions, sorted(positions))

    def test_step_order(self) -> None:
        text = self.run_text()
        order = [
            "repo_signing.py plan --legacy tools/legacy_placeholder_bundles.txt",
            "repo_signing.py regenerate-index --legacy tools/legacy_placeholder_bundles.txt",
            'cosign sign-blob --yes --bundle "${archive}.bundle" "$archive"',
            "cosign sign-blob --yes --bundle index.json.bundle index.json",
            """cp index.json.bundle "index-bundles/$(sha256sum index.json | cut -d' ' -f1).bundle\"""",
            "repo_signing.py check --strict --cosign cosign",
            "repo_signing.py prune-legacy",
            "git commit",
            "git bundle create",
        ]
        positions = [text.index(item) for item in order]
        self.assertEqual(positions, sorted(positions))

    def test_plan_and_regenerate_verify_with_cosign(self) -> None:
        for command in ["repo_signing.py plan", "repo_signing.py regenerate-index"]:
            step = next(step for step in self.steps if command in step.get("run", ""))
            self.assertIn("--cosign cosign", step["run"])

    def test_strict_check_has_no_legacy_allowance(self) -> None:
        check = next(step for step in self.steps if "repo_signing.py check" in step.get("run", ""))
        self.assertNotIn("--legacy", check["run"])
        self.assertIn("--strict", check["run"])

    def test_no_expression_reaches_a_shell(self) -> None:
        for step in self.steps + self.push_steps:
            self.assertNotIn("${{", step.get("run", ""), step.get("name"))


class CiWorkflowTest(unittest.TestCase):
    def test_checkouts_fetch_the_full_history(self) -> None:
        # repo_signing.py anchors on the signed index in history and refuses a shallow clone.
        jobs = load(WORKFLOWS / "ci.yml")["jobs"]
        for name in ["rustup-dist-publish", "bundles"]:
            checkout = next(step for step in jobs[name]["steps"] if step.get("uses", "").startswith("actions/checkout@"))
            self.assertEqual(checkout.get("with", {}).get("fetch-depth"), 0, name)


class PublishPackageHandoverTest(unittest.TestCase):
    def setUp(self) -> None:
        steps = load(PUBLISH)["jobs"]["publish"]["steps"]
        self.commit = next(step for step in steps if step.get("name") == "Commit repository update")["run"]

    def test_never_stages_a_bundle_or_the_index(self) -> None:
        adds = [line.strip() for line in self.commit.splitlines() if line.strip().startswith("git add")]
        self.assertEqual(adds, ["git add -- artifacts packages ':(exclude)*.bundle'"])
        self.assertIn("grep -E '\\.bundle$|^index\\.json$'", self.commit)

    def test_guard_runs_before_the_commit(self) -> None:
        self.assertLess(self.commit.index("refusing to commit a bundle"), self.commit.index("git commit"))


class PublishPackageBuildEnvTest(unittest.TestCase):
    """The guest SDK's cargo-yurt parses `cargo tree` output and fails on ANSI color codes.

    dtolnay/rust-toolchain exports CARGO_TERM_COLOR=always unless the variable is already set,
    so the job must set it to never before that step runs, and no step may turn it back on.
    """

    def setUp(self) -> None:
        self.job = load(PUBLISH)["jobs"]["build"]

    def test_cargo_color_is_off_for_the_whole_job(self) -> None:
        self.assertEqual(self.job.get("env", {}).get("CARGO_TERM_COLOR"), "never")
        for step in self.job["steps"]:
            self.assertNotIn("CARGO_TERM_COLOR", step.get("env", {}), step.get("name"))
            self.assertNotIn("CARGO_TERM_COLOR", step.get("run", ""), step.get("name"))



class PublishPackagePortsTest(unittest.TestCase):
    """Which yurt-ports directory and which dependency stages each package builds from."""

    def setUp(self) -> None:
        self.wf = load(PUBLISH)
        # The plan job's steps, then the build job's; step() also finds the publish and push jobs'.
        self.steps = self.wf["jobs"]["plan"]["steps"] + self.wf["jobs"]["build"]["steps"]
        self.publish_steps = self.wf["jobs"]["publish"]["steps"] + self.wf["jobs"]["push"]["steps"]

    def step(self, name: str) -> dict:
        return next(step for step in self.steps + self.publish_steps if step.get("name") == name)

    def test_a_run_off_main_stops_before_anything_else(self) -> None:
        # The commit step pushes HEAD:main; a dispatch from another branch
        # must never get there.
        self.assertEqual(self.steps[0]["name"], "Runs on main only")
        self.assertEqual(self.steps[0]["env"]["REF"], "${{ github.ref }}")
        self.assertIn('[ "$REF" = refs/heads/main ]', self.steps[0]["run"])

    def test_ports_commit_is_an_input_and_must_be_on_main(self) -> None:
        trigger = self.wf.get("on", self.wf.get(True))
        self.assertIn("ports_sha", trigger["workflow_dispatch"]["inputs"])
        checkout = self.step("Check out yurt-ports")["with"]
        self.assertEqual(checkout["ref"], "${{ inputs.ports_sha }}")
        self.assertEqual(checkout["fetch-depth"], 0)
        names = [step.get("name") for step in self.steps]
        self.assertLess(names.index("The yurt-ports commit is well-formed"), names.index("Check out yurt-ports"))
        self.assertIn("git merge-base --is-ancestor HEAD origin/main", self.step("The yurt-ports commit is on main")["run"])
        self.assertLess(names.index("The yurt-ports commit is on main"), names.index("Build package artifact"))

    def test_reference_lapack_build_uses_isolated_compiler_credentials(self) -> None:
        native = self.step("Stage the native compilers for Reference LAPACK")
        self.assertIn("ports/flang/scripts/build.sh", native["run"])
        self.assertIn("ports/clang/scripts/build.sh", native["run"])
        self.assertIn("ports/yurt-sdk-libs/scripts/build.sh", native["run"])
        self.assertIn("PACKAGE_READ_TOKEN", native["env"]["GH_TOKEN"])
        deps = self.step("Build dependency stages")
        self.assertNotIn("PACKAGE_READ_TOKEN", str(deps))
        self.assertEqual(native["if"], "matrix.package == 'reference-lapack'")
        names = [step.get("name") for step in self.steps]
        self.assertLess(names.index(native["name"]), names.index(deps["name"]))

    def test_the_cpython_chain_is_built_before_its_packages(self) -> None:
        deps = self.step("Build dependency stages")
        self.assertEqual(deps["if"], """contains(fromJSON('["curl", "openssl-dev", "curl-dev", "mariadb-connector-c", "libpq", "git", "python-set", "perl", "pkg", "bash"]'), matrix.package)""")
        # The Python set builds the cpython chain, with the host Python it builds with, and
        # Reference LAPACK for numpy. Datasette, pip and setuptools compile their bytecode with it.
        self.assertEqual(
            self.step("Set up the host Python the cpython chain builds with")["if"],
            """contains(fromJSON('["python-set", "datasette", "pip", "setuptools"]'), matrix.package)""",
        )
        run = deps["run"]
        # Once, in yurt-ports' scripts/build-playground-image.sh order: libffi before either
        # interpreter (without its stage cpython builds with _ctypes disabled and only
        # `import ctypes` would tell); numpy and pyzmq against cpython-base (their own build.sh
        # outside port-cache.sh would look for cpython's full stage); cpython, which links
        # their extensions in and whose stage python and python-dev pack; matplotlib, which only
        # the next one links; the
        # sealable interpreter python-seal packs, its admission check included; and last
        # cpython-browser: python's interpreter for browsers, from what the cpython step linked.
        self.assertIn(
            'python-set) ports="zlib bzip2 xz openssl libzmq sqlite libffi cpython-base pyzmq numpy cpython matplotlib cpython-seal cpython-browser" ;;',
            run,
        )
        self.assertEqual(deps["env"]["YURT_PORT_CACHE"], "off")
        # The package step only packs numpy's and pyzmq's stages (and reference-lapack's, which it
        # builds first to record the yurt-ports commit in it).
        package = self.step("Build package artifact")["run"]
        self.assertIn("numpy | pyzmq) skip=1 ;;", package)
        self.assertIn('YURT_PACKAGE_SKIP_BUILD=$skip "yurt-ports/ports/${port}/scripts/package.sh"', package)
        self.assertNotIn("YURT_PACKAGE_SKIP_BUILD", self.step("Build package artifact")["env"])

    def test_the_compiler_set_is_a_choice_and_so_is_each_of_its_packages(self) -> None:
        # Each of the three is tested with the other two, so their first releases go together.
        trigger = self.wf.get("on", self.wf.get(True))
        options = trigger["workflow_dispatch"]["inputs"]["package"]["options"]
        for package in ["compiler-set", "yurt-sdk-libs", "clang", "flang"]:
            self.assertIn(package, options)

    def test_the_sdk_libraries_are_packed_from_the_sdk_that_yurt_ports_pins(self) -> None:
        # yurt-sdk-libs refuses any SDK but its own version. The installed SDK is the one
        # that the yurtos-kernel checkout names, so that is yurt-ports' KERNEL_REV.
        pin = self.step("Read yurt-ports' yurtos-kernel commit")
        self.assertEqual(pin["id"], "kernel_pin")
        self.assertEqual(
            pin["if"], """contains(fromJSON('["yurt-sdk-libs", "compiler-set", "reference-lapack"]'), matrix.package)"""
        )
        self.assertEqual(self.step("Check out yurtos-kernel")["with"]["ref"], "${{ steps.kernel_pin.outputs.rev }}")
        names = [step.get("name") for step in self.steps]
        self.assertLess(names.index("The yurt-ports commit is on main"), names.index(pin["name"]))
        self.assertLess(names.index(pin["name"]), names.index("Check out yurtos-kernel"))
        for text, rev in {"KERNEL_REV=" + "a" * 40: "a" * 40, "KERNEL_REV=main": None, "": None}.items():
            with self.subTest(text=text), tempfile.TemporaryDirectory() as directory:
                pins = Path(directory, "yurt-ports/.github/ci-pins.env")
                pins.parent.mkdir(parents=True)
                pins.write_text(f"# pins\n{text}\nIMAGE_RELEASE=x\n")
                output = Path(directory, "output")
                output.touch()
                done = subprocess.run(["bash", "-c", pin["run"]], cwd=directory, capture_output=True, text=True,
                                      env={**os.environ, "GITHUB_OUTPUT": str(output)})
                self.assertEqual(done.returncode == 0, rev is not None, done.stdout + done.stderr)
                self.assertEqual(output.read_text(), f"rev={rev}\n" if rev else "")

    def test_the_python_set_is_one_choice(self) -> None:
        # The seven share one yurt_N build and one cpython build, so one run publishes them.
        trigger = self.wf.get("on", self.wf.get(True))
        options = trigger["workflow_dispatch"]["inputs"]["package"]["options"]
        self.assertIn("python-set", options)
        for package in ["python", "numpy", "pyzmq", "jupyter-kernel", "python-seal", "python-dev", "python-browser"]:
            self.assertNotIn(package, options)
        self.assertEqual(
            self.wf["env"],
            {
                "PACKAGES": "${{ inputs.package == 'list' && inputs.packages || inputs.package == 'python-set' && 'python numpy pyzmq jupyter-kernel python-seal python-dev python-browser' || inputs.package == 'compiler-set' && 'yurt-sdk-libs clang flang' || inputs.package }}"
            },
        )

    def test_git_links_gnutls_not_openssl(self) -> None:
        # Git is GPL-2.0-only: its HTTPS transport is a private libcurl on
        # the gnutls port, never OpenSSL (YurtOS/yurt-sandbox#527).
        run = self.step("Build dependency stages")["run"]
        self.assertIn('git) ports="zlib gmp nettle libtasn1 gnutls" ;;', run)
        git_line = next(line for line in run.splitlines() if line.strip().startswith("git)"))
        self.assertNotIn("openssl", git_line)
        self.assertNotIn("curl", git_line)

    def test_the_container_basics_have_what_their_builds_need(self) -> None:
        # What Dockerfiles ask for first (yurt-ports#505). bash links ncurses' stage and stops
        # without it; eudev's configure needs gperf, which it does not install itself.
        trigger = self.wf.get("on", self.wf.get(True))
        options = trigger["workflow_dispatch"]["inputs"]["package"]["options"]
        for package in ["bash", "tini", "eudev", "tzdata"]:
            self.assertIn(package, options)
        self.assertIn('bash) ports="ncurses" ;;', self.step("Build dependency stages")["run"])
        gperf = self.step("Install gperf")
        self.assertEqual(gperf["if"], "matrix.package == 'eudev'")
        self.assertIn("apt-get install -y -q gperf", gperf["run"])
        names = [step.get("name") for step in self.steps]
        self.assertLess(names.index("Install gperf"), names.index("Build package artifact"))

    def test_the_client_libraries_are_built_on_their_dependencies(self) -> None:
        # What pip compiles pycurl, mysqlclient and psycopg against (yurt-ports#439, #168).
        # openssl-dev and curl-dev only repack another port's stage, so that port is built too.
        trigger = self.wf.get("on", self.wf.get(True))
        options = trigger["workflow_dispatch"]["inputs"]["package"]["options"]
        deps = self.step("Build dependency stages")
        for package, ports in {
            "openssl-dev": "openssl",
            "curl-dev": "zlib openssl curl",
            "mariadb-connector-c": "zlib openssl",
            "libpq": "openssl",
        }.items():
            with self.subTest(package=package):
                self.assertIn(package, options)
                self.assertIn(f'"{package}"', deps["if"])
                self.assertIn(f'{package}) ports="{ports}" ;;', deps["run"])

    def test_what_clang_depends_on_is_publishable(self) -> None:
        # pkg skips a release whose dependencies the index lacks: without these two it
        # installs an old clang and does not say why.
        trigger = self.wf.get("on", self.wf.get(True))
        options = trigger["workflow_dispatch"]["inputs"]["package"]["options"]
        for package in ["binaryen", "yurt-wasm-postlink"]:
            self.assertIn(package, options)
        # yurt-wasm-postlink's port exports a pinned yurt-toolchain commit with git archive.
        checkout = self.step("Check out yurt-toolchain")
        self.assertEqual(checkout["if"], "matrix.package == 'yurt-wasm-postlink'")
        self.assertEqual(checkout["with"]["repository"], "YurtOS/yurt-toolchain")
        self.assertEqual(checkout["with"]["fetch-depth"], 0)
        self.assertEqual(checkout["with"]["token"], "${{ secrets.PACKAGE_READ_TOKEN }}")
        names = [step.get("name") for step in self.steps]
        self.assertLess(names.index("Check out yurt-toolchain"), names.index("Build package artifact"))
        self.assertEqual(
            self.step("Build package artifact")["env"]["YURT_TOOLCHAIN_SOURCE"],
            "${{ github.workspace }}/" + checkout["with"]["path"],
        )

    def test_pkg_builds_its_pinned_yurt_pkg_against_a_fresh_sqlite(self) -> None:
        # rusqlite is not bundled on wasm32: the pkg port links the sqlite
        # port's stage, which nothing else in this job builds.
        deps = self.step("Build dependency stages")
        self.assertIn('"pkg"', deps["if"])
        self.assertIn('pkg) ports="sqlite" ;;', deps["run"])
        # The pkg port refuses a yurt-pkg checkout other than the one its
        # port.toml pins.
        pin = self.step("Read the pkg port's yurt-pkg commit")
        self.assertEqual(pin["if"], "inputs.package == 'pkg'")
        # The checkout's ref names this id: a rename would fall back to main.
        self.assertEqual(pin["id"], "pkg_pin")
        self.assertIn("yurt-ports/ports/pkg/port.toml", pin["run"])
        names = [step.get("name") for step in self.steps]
        self.assertLess(names.index("Check out yurt-ports"), names.index("Read the pkg port's yurt-pkg commit"))
        self.assertLess(names.index("Read the pkg port's yurt-pkg commit"), names.index("Check out yurt-pkg"))
        self.assertEqual(self.step("Check out yurt-pkg")["with"]["ref"], "${{ steps.pkg_pin.outputs.rev }}")

    def test_no_checkout_leaves_a_token_in_a_clone(self) -> None:
        for step in self.steps + self.publish_steps:
            if step.get("uses", "").startswith("actions/checkout@"):
                self.assertIs(step.get("with", {}).get("persist-credentials"), False, step.get("name"))
        push = self.step("Push to main")
        self.assertEqual(push["env"]["PUSH_TOKEN"], "${{ steps.writer.outputs.token }}")
        # The header is built with no trace on, masked, and given to the fetch and push only.
        run = push["run"]
        self.assertNotIn("set -x", run)
        self.assertNotIn("set -euxo", run)
        self.assertIn('echo "::add-mask::$auth"', run)
        self.assertIn('git -c "http.https://github.com/.extraheader=AUTHORIZATION: basic $auth" push origin HEAD:main', run)

    def test_only_private_release_ports_get_a_token_for_their_build(self) -> None:
        env = self.step("Build package artifact")["env"]
        self.assertEqual(
            env["GH_TOKEN"],
            """${{ contains(fromJSON('["node", "yurt-sdk-libs", "clang", "flang", "compiler-set", "python-build-tools", "cmake", "rust"]'), matrix.package) && secrets.PACKAGE_READ_TOKEN || '' }}""",
        )

    def test_new_packages_are_choices_and_sudo_is_not(self) -> None:
        # PyYAML reads the `on:` key as True.
        trigger = self.wf.get("on", self.wf.get(True))
        options = trigger["workflow_dispatch"]["inputs"]["package"]["options"]
        for package in ["python-set", "reference-lapack", "pip", "setuptools", "datasette", "node", "gemini-cli", "perl", "make", "zstd", "pkgconf", "zlib", "cmake", "libjpeg-turbo", "libomp", "shadow", "btop", "file", "glow", "lazygit", "python-build-tools"]:
            self.assertIn(package, options)
        # The image's bootstrap: an install of sudo would replace the sudo it runs under.
        self.assertNotIn("sudo", options)

    def test_every_go_port_gets_yurt_go_and_bootstrap_go(self) -> None:
        # go, gh, glow and lazygit build with the yurt-go toolchain their port pins.
        go_ports = "contains(fromJSON('[\"gh\", \"go\", \"glow\", \"lazygit\"]'), matrix.package)"
        for name in ["Check out yurt-go", "Set up bootstrap Go"]:
            self.assertEqual(self.step(name)["if"], go_ports, name)


if __name__ == "__main__":
    unittest.main()
