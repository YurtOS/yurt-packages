"""tools/wheelhouse.py: what it makes public, and the page pip reads."""

import hashlib
import io
import json
import re
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "wheelhouse.py"
WHEEL = "demo-1.0-cp314-cp314-linux_wasm32.whl"


def run(*args):
    return subprocess.run([sys.executable, "-I", str(TOOL), *map(str, args)], capture_output=True, text=True)


class WheelhouseTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)

    def unpack(self, files, listed=None, schema=1):
        listed = {n: hashlib.sha256(d).hexdigest() for n, d in files.items()} if listed is None else listed
        manifest = {
            "schema": schema,
            "wheels": [{"file": n, "sha256": s} for n, s in listed.items()],
        }
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w") as tar:
            for name, data in {"MANIFEST.json": json.dumps(manifest).encode(), **files}.items():
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        archive = self.dir / "a.tar.zst"
        packed = subprocess.run(["zstd", "-q"], input=raw.getvalue(), capture_output=True, check=True).stdout
        archive.write_bytes(packed)
        return run("unpack", "--archive", archive, "--into", self.dir / "wheels")

    def refused(self, result, why):
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(why, result.stderr)
        self.assertFalse((self.dir / "wheels").exists())

    def test_unpack_leaves_only_the_checked_wheels(self):
        result = self.unpack({WHEEL: b"wheel"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([p.name for p in (self.dir / "wheels").iterdir()], [WHEEL])

    def test_unpack_refuses_what_the_manifest_does_not_vouch_for(self):
        self.refused(self.unpack({WHEEL: b"wheel"}, listed={WHEEL: "0" * 64}), "sha256 does not match")
        self.refused(self.unpack({WHEEL: b"wheel"}, listed={}), "manifest and archive differ")
        self.refused(self.unpack({WHEEL: b"wheel"}, schema=2), "no manifest of schema 1")
        self.refused(self.unpack({"../" + WHEEL: b"wheel"}), "is not a wheel")
        self.refused(self.unpack({"notes.txt": b"private"}), "is not a wheel")
        self.refused(self.unpack({"demo-py3-none-any.whl": b"wheel"}), "is not a wheel for Yurt")
        for tags in ("cp314-cp314-linux_x86_64", "cp315-cp315-linux_wasm32", "cp314-abi3-linux_wasm32", "cp314-none-any"):
            self.refused(self.unpack({f"demo-1.0-{tags}.whl": b"wheel"}), "is not a wheel for Yurt")

    def test_a_program_and_a_pure_wheel_are_for_yurt_too(self):
        result = self.unpack({"ruff-1.0-py3-none-linux_wasm32.whl": b"r", "pure-1.0-py3-none-any.whl": b"p"})
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_the_page_links_to_each_wheel_with_its_sha256(self):
        wheels = self.dir / "wheels/wheelhouse-3.14-2"
        wheels.mkdir(parents=True)
        (wheels / WHEEL).write_bytes(b"wheel")
        (wheels / "local-1.0+yurt-py3-none-any.whl").write_bytes(b"pure")
        page = self.dir / "wheels/3.14/index.html"
        result = run("page", "--wheels", wheels, "--out", page)
        self.assertEqual(result.returncode, 0, result.stderr)
        folder = "../wheelhouse-3.14-2/"
        self.assertEqual(
            re.findall(r'href="([^"]+)"', page.read_text()),
            [
                f"{folder}{WHEEL}#sha256={hashlib.sha256(b'wheel').hexdigest()}",
                f"{folder}local-1.0%2Byurt-py3-none-any.whl#sha256={hashlib.sha256(b'pure').hexdigest()}",
            ],
        )

    def test_a_page_without_wheels_is_refused(self):
        (self.dir / "empty").mkdir()
        result = run("page", "--wheels", self.dir / "empty", "--out", self.dir / "index.html")
        self.assertIn("no wheel", result.stderr)
        self.assertFalse((self.dir / "index.html").exists())


if __name__ == "__main__":
    unittest.main()
