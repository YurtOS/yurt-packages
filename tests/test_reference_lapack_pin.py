"""tools/reference_lapack_pin.py, and where publish-package.yml runs it.

The Python set links the reference-lapack release pins/reference-lapack.json names instead of
building it. The pin must name a published release, the archive must have the pinned sha256,
record the pin's ports_sha and hold what numpy links, and the release's build inputs in yurt-ports
must not have changed since that commit; any failure stops the run without unpacking anything.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

try:
    import yaml
except ImportError as error:  # fail loudly: the workflow tests must never be skipped
    raise ImportError("PyYAML is required for the workflow tests: pip install pyyaml==6.0.2") from error

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import reference_lapack_pin  # noqa: E402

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
VERSION, BUILD = "3.12.0", "yurt_0"
FILES = {
    "usr/lib/liblapack.a": b"lapack",
    "usr/lib/libcblas.a": b"cblas",
    "usr/lib/libblas.a": b"blas",
    "usr/lib/libflang_rt.runtime.a": b"flang_rt",
    "usr/include/cblas.h": b"/* cblas */",
    "usr/include/cblas_mangling.h": b"/* mangling */",
    "usr/share/doc/reference-lapack/LAPACK-LICENSE": b"license",
}
PROVENANCE = "usr/share/doc/reference-lapack/yurt-ports-commit"
CI_PINS = """KERNEL_REV=e7aee5a5496da63eb4136c7600c3999e5a55cae4
IMAGE_RELEASE=playground-image-1
IMAGE_SHA256=6c760452587f59833c4d4e3c0b5f3fac5d142a45924ae8b83afcc1b12008792e
YURT_CLI_RELEASE=yurt-cli-1
YURT_CLI_SHA256=326140766c4902e91b009c25a47d738898f14e85d29b98b53c8e9035222b1fec
YURT_RUST_RELEASE=rust-v1.98.1-0.0.9
"""


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True, text=True).stdout.strip()


def yurtpkg(files: dict[str, bytes]) -> bytes:
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for name, data in {"info/index.json": b"{}", **files}.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    return subprocess.run(["zstd", "-q", "-c"], input=raw.getvalue(), check=True, capture_output=True).stdout


class PinCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        # yurt-ports: the release is built from `built`; `later` changes another port only.
        self.ports = base / "yurt-ports"
        for port in ("reference-lapack", "yurt-sdk-libs", "clang", "flang", "numpy"):
            (self.ports / "ports" / port).mkdir(parents=True)
            (self.ports / "ports" / port / "port.toml").write_text('version = "1"\n')
        (self.ports / ".github").mkdir()
        self.ci_pins = self.ports / ".github" / "ci-pins.env"
        self.ci_pins.write_text(CI_PINS)
        git(self.ports, "init", "-q", "-b", "main")
        git(self.ports, "add", ".")
        git(self.ports, "commit", "-q", "-m", "built")
        self.built = git(self.ports, "rev-parse", "HEAD")
        (self.ports / "ports" / "numpy" / "port.toml").write_text('version = "2.5.1"\n')
        git(self.ports, "commit", "-q", "-am", "later")
        # yurt-packages: the published release and the pin.
        self.repo = base / "yurt-packages"
        self.url = f"artifacts/reference-lapack/{VERSION}/reference-lapack-{VERSION}-{BUILD}.yurtpkg"
        (self.repo / self.url).parent.mkdir(parents=True)
        (self.repo / "packages").mkdir()
        (self.repo / "pins").mkdir()
        self.publish({**FILES, PROVENANCE: f"{self.built}\n".encode()})
        self.dest = self.ports / "ports" / "reference-lapack" / "build" / "stage"

    def publish(self, files: dict[str, bytes]) -> None:
        """Publish an archive of files and pin it, built from self.built."""
        self.archive_bytes = yurtpkg(files)
        self.sha256 = hashlib.sha256(self.archive_bytes).hexdigest()
        (self.repo / self.url).write_bytes(self.archive_bytes)
        self.entry = {"version": VERSION, "build": BUILD, "url": self.url, "sha256": self.sha256, "yanked": False}
        self.write_metadata()
        self.pin = {"version": VERSION, "build": BUILD, "sha256": self.sha256, "ports_sha": self.built}
        self.write_pin()

    def write_metadata(self) -> None:
        metadata = {"name": "reference-lapack", "versions": [self.entry]}
        (self.repo / "packages" / "reference-lapack.json").write_text(json.dumps(metadata))

    def write_pin(self) -> None:
        (self.repo / "pins" / "reference-lapack.json").write_text(json.dumps(self.pin))

    def stage(self) -> tuple[int, str]:
        out = io.StringIO()
        argv = ["stage", "--repo-root", str(self.repo), "--ports", str(self.ports), "--dest", str(self.dest)]
        with redirect_stdout(out):
            code = reference_lapack_pin.main(argv)
        return code, out.getvalue()

    def assert_refused(self, *fragments: str) -> None:
        code, out = self.stage()
        self.assertEqual(code, 1, out)
        self.assertTrue(out.startswith("::error::"), out)
        for fragment in fragments:
            self.assertIn(fragment, out)
        self.assertFalse(self.dest.exists(), "nothing is unpacked when a check fails")


class StageTest(PinCase):
    def test_unpacks_the_pinned_release_when_the_port_is_unchanged(self) -> None:
        code, out = self.stage()
        self.assertEqual(code, 0, out)
        self.assertIn(f"built from yurt-ports {self.built}", out)
        for name, data in FILES.items():
            self.assertEqual((self.dest / name).read_bytes(), data)
        self.assertEqual((self.dest / PROVENANCE).read_text(), f"{self.built}\n")
        self.assertFalse((self.dest / "info").exists(), "the package metadata is not part of the stage")

    def test_refuses_a_stale_pin_when_the_port_changed(self) -> None:
        (self.ports / "ports" / "reference-lapack" / "port.toml").write_text('version = "3.12.1"\n')
        git(self.ports, "commit", "-q", "-am", "lapack changed")
        self.assert_refused("ports/reference-lapack changed", self.built, "stale", "Publish reference-lapack")

    def test_refuses_a_stale_pin_when_a_compiler_port_changed(self) -> None:
        for port in ("yurt-sdk-libs", "clang", "flang"):
            with self.subTest(port=port):
                (self.ports / "ports" / port / "build.sh").write_text("# changed\n")
                git(self.ports, "add", ".")
                git(self.ports, "commit", "-q", "-m", f"{port} changed")
                self.assert_refused(f"ports/{port} changed", self.built, "stale")
                git(self.ports, "reset", "-q", "--hard", "HEAD~1")

    def test_refuses_a_stale_pin_when_the_yurt_cli_or_image_pin_changed(self) -> None:
        for key in ("YURT_CLI_SHA256", "IMAGE_RELEASE"):
            with self.subTest(key=key):
                self.ci_pins.write_text(CI_PINS.replace(f"{key}=", f"{key}=changed-"))
                git(self.ports, "commit", "-q", "-am", f"{key} changed")
                self.assert_refused("the Yurt CLI and image pins in .github/ci-pins.env changed", self.built, "stale")
                git(self.ports, "reset", "-q", "--hard", "HEAD~1")

    def test_refuses_when_ci_pins_has_no_yurt_cli_or_image_pins(self) -> None:
        # A ci-pins.env with neither would compare equal to itself and hide a stale pin.
        self.ci_pins.write_text("YURT_RUST_RELEASE=rust-v1.98.1-0.0.9\n")
        git(self.ports, "commit", "-q", "-am", "ci-pins lost its Yurt pins")
        self.assert_refused("has no YURT_CLI_* or IMAGE_* pins")

    def test_an_unrelated_ci_pin_change_keeps_the_pin(self) -> None:
        self.ci_pins.write_text(CI_PINS.replace("YURT_RUST_RELEASE=", "YURT_RUST_RELEASE=changed-"))
        git(self.ports, "commit", "-q", "-am", "rust pin changed")
        code, out = self.stage()
        self.assertEqual(code, 0, out)

    def test_refuses_a_pin_whose_ports_sha_is_not_the_recorded_one(self) -> None:
        # Built from `built`, pinned as built from the later commit (where nothing it reads
        # changed): the pin must name the commit the release records.
        later = git(self.ports, "rev-parse", "HEAD")
        self.pin["ports_sha"] = later
        self.write_pin()
        self.assert_refused(f"was built from yurt-ports {self.built}, not the pinned ports_sha {later}")

    def test_refuses_an_archive_that_records_no_commit(self) -> None:
        self.publish(FILES)
        self.assert_refused("records no yurt-ports commit", PROVENANCE)

    def test_refuses_an_archive_without_what_numpy_links(self) -> None:
        for name in ("usr/lib/libflang_rt.runtime.a", "usr/include/cblas_mangling.h"):
            with self.subTest(name=name):
                files = {k: v for k, v in FILES.items() if k != name}
                self.publish({**files, PROVENANCE: f"{self.built}\n".encode()})
                self.assert_refused("lacks what numpy links", name)
        self.publish({**FILES, "usr/lib/libblas.a": b"", PROVENANCE: f"{self.built}\n".encode()})
        self.assert_refused("lacks what numpy links: usr/lib/libblas.a")

    def test_refuses_an_archive_that_is_not_the_pinned_digest(self) -> None:
        # The metadata and the pin agree; the bytes in artifacts/ do not.
        (self.repo / self.url).write_bytes(yurtpkg({**FILES, "lib/liblapack.a": b"other"}))
        self.assert_refused("not the pinned", self.sha256)

    def test_refuses_a_pin_the_published_metadata_does_not_match(self) -> None:
        self.entry["sha256"] = "0" * 64
        self.write_metadata()
        self.assert_refused("published with sha256", "not the pinned")

    def test_refuses_an_unpublished_release(self) -> None:
        self.pin["build"] = "yurt_1"
        self.write_pin()
        self.assert_refused("reference-lapack 3.12.0-yurt_1 is not published")

    def test_refuses_a_yanked_release(self) -> None:
        self.entry["yanked"] = True
        self.write_metadata()
        self.assert_refused("is yanked")

    def test_refuses_a_missing_or_malformed_pin(self) -> None:
        for broken in ({k: v for k, v in self.pin.items() if k != "ports_sha"}, {**self.pin, "extra": "x"}):
            with self.subTest(broken=sorted(broken)):
                self.pin = broken
                self.write_pin()
                self.assert_refused("must hold exactly")
        self.pin = {"version": VERSION, "build": BUILD, "sha256": self.sha256.upper(), "ports_sha": self.built}
        self.write_pin()
        self.assert_refused("sha256 must be")
        self.pin = {"version": VERSION, "build": BUILD, "sha256": self.sha256, "ports_sha": self.built[:12]}
        self.write_pin()
        self.assert_refused("ports_sha must be")
        (self.repo / "pins" / "reference-lapack.json").unlink()
        self.assert_refused("reading pins/reference-lapack.json")

    def test_refuses_a_pinned_commit_the_checkout_does_not_have(self) -> None:
        self.pin["ports_sha"] = "1" * 40
        self.write_pin()
        self.assert_refused(f"yurt-ports {'1' * 40} has no ports/reference-lapack")

    def test_refuses_to_unpack_over_an_existing_stage(self) -> None:
        self.dest.mkdir(parents=True)
        code, out = self.stage()
        self.assertEqual(code, 1, out)
        self.assertIn("already exists", out)
        self.assertEqual(list(self.dest.iterdir()), [])


class CommittedPinTest(unittest.TestCase):
    def test_the_committed_pin_names_a_published_archive_with_its_digest(self) -> None:
        pin = reference_lapack_pin.read_pin(ROOT)
        archive = reference_lapack_pin.check_published(ROOT, pin)
        self.assertEqual(hashlib.sha256(archive.read_bytes()).hexdigest(), pin["sha256"])


class WorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.steps = yaml.safe_load(PUBLISH.read_text())["jobs"]["build"]["steps"]
        self.names = [step.get("name") for step in self.steps]

    def step(self, name: str) -> dict:
        return self.steps[self.names.index(name)]

    def test_the_python_set_stages_the_pinned_release_before_its_chain(self) -> None:
        staged = self.step("Stage the pinned Reference LAPACK")
        self.assertEqual(staged["if"], "matrix.package == 'python-set'")
        self.assertIn("python3 yurt-packages/tools/reference_lapack_pin.py stage", staged["run"])
        self.assertIn("--dest yurt-ports/ports/reference-lapack/build/stage", staged["run"])
        self.assertLess(self.names.index("Stage the pinned Reference LAPACK"), self.names.index("Build dependency stages"))

    def test_the_python_set_chain_does_not_build_reference_lapack(self) -> None:
        run = self.step("Build dependency stages")["run"]
        chain = next(line for line in run.splitlines() if line.strip().startswith("python-set)"))
        self.assertNotIn("reference-lapack", chain)
        self.assertIn("pyzmq numpy cpython", chain)

    def test_only_reference_lapack_sets_up_its_yurt_build(self) -> None:
        for name in (
            "Install the pinned Yurt build environment for Reference LAPACK",
            "Stage the native compilers for Reference LAPACK",
        ):
            self.assertEqual(self.step(name)["if"], "matrix.package == 'reference-lapack'", name)


if __name__ == "__main__":
    unittest.main()
