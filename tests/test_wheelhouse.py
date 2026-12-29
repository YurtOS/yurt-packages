"""tools/wheelhouse.py: what it makes public, and the index pip reads."""

import hashlib
import io
import json
import re
import shutil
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


def release(tag, *names, draft=False, digest="sha256:" + "a" * 64):
    base = f"https://github.com/YurtOS/yurt-packages/releases/download/{tag}/"
    assets = [{"name": n, "digest": digest, "browser_download_url": base + n} for n in names]
    return {"tag_name": tag, "draft": draft, "assets": assets}


class WheelhouseTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)

    def unpack(self, files, tag="wheelhouse-yurt_9-1", build="yurt_9", listed=None, schema=1):
        listed = {n: hashlib.sha256(d).hexdigest() for n, d in files.items()} if listed is None else listed
        manifest = {
            "schema": schema,
            "python_build": build,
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
        return run("unpack", "--archive", archive, "--tag", tag, "--into", self.dir / "wheels")

    def refused(self, result, why):
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(why, result.stderr)
        self.assertFalse((self.dir / "wheels").exists())

    def test_unpack_leaves_only_the_checked_wheels(self):
        result = self.unpack({WHEEL: b"wheel"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([p.name for p in (self.dir / "wheels").iterdir()], [WHEEL])

    def test_unpack_refuses_what_the_manifest_does_not_vouch_for(self):
        self.refused(self.unpack({WHEEL: b"wheel"}, build="yurt_8"), "built for python yurt_8")
        self.refused(self.unpack({WHEEL: b"wheel"}, listed={WHEEL: "0" * 64}), "sha256 does not match")
        self.refused(self.unpack({WHEEL: b"wheel"}, listed={}), "manifest and archive differ")
        self.refused(self.unpack({WHEEL: b"wheel"}, schema=2), "no manifest of schema 1")
        self.refused(self.unpack({"../" + WHEEL: b"wheel"}), "is not a wheel")
        self.refused(self.unpack({"notes.txt": b"private"}), "is not a wheel")
        self.refused(self.unpack({"demo-py3-none-any.whl": b"wheel"}), "is not a wheel for Yurt")
        self.refused(self.unpack({"demo-1.0-cp314-cp314-linux_x86_64.whl": b"wheel"}), "is not a wheel for Yurt")
        self.refused(self.unpack({WHEEL: b"wheel"}, tag="wheelhouse-yurt_9-1/x"), "is not wheelhouse-yurt_N-M")

    def index(self, *releases):
        path = self.dir / "releases.json"
        path.write_text(json.dumps(releases))
        return run("index", "--releases", path, "--into", self.dir / "site")

    def test_index_links_the_newest_release_of_each_build_with_its_sha256(self):
        result = self.index(
            release("wheelhouse-yurt_9-2", WHEEL, "notes.txt"),
            release("wheelhouse-yurt_9-10", WHEEL),
            release("wheelhouse-yurt_9-11", WHEEL, draft=True),
            release("wheelhouse-yurt_10-1", WHEEL),
            release("yurt-cli-v0.1.4", "yurt.tar.zst"),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        site = self.dir / "site"
        self.assertEqual(sorted(p.name for p in site.iterdir()), ["3.14", "index.html", "yurt_10", "yurt_9"])
        links = re.findall(r'href="([^"]+)"', (site / "yurt_9/index.html").read_text())
        url = f"https://github.com/YurtOS/yurt-packages/releases/download/wheelhouse-yurt_9-10/{WHEEL}"
        self.assertEqual(links, [f"{url}#sha256={'a' * 64}"])
        self.assertEqual(re.findall(r'href="([^"]+)"', (site / "index.html").read_text()), ["yurt_9/", "yurt_10/", "3.14/"])
        self.assertIn("wheelhouse-yurt_10-1/", (site / "3.14/index.html").read_text())

    def test_index_gives_a_build_the_wheels_of_an_earlier_one_until_it_has_its_own(self):
        self.assertEqual(self.index(release("wheelhouse-yurt_11-1", WHEEL)).returncode, 0)
        site = self.dir / "site"
        for folder in ("yurt_11", "yurt_12", "3.14"):
            self.assertIn("wheelhouse-yurt_11-1/", (site / folder / "index.html").read_text())
        shutil.rmtree(site)
        both = release("wheelhouse-yurt_11-1", WHEEL), release("wheelhouse-yurt_12-1", WHEEL)
        self.assertEqual(self.index(*both).returncode, 0)
        for folder in ("yurt_12", "3.14"):
            self.assertIn("wheelhouse-yurt_12-1/", (site / folder / "index.html").read_text())

    def test_index_with_no_wheelhouse_yet_still_deploys(self):
        self.assertEqual(self.index(release("yurt-cli-v0.1.4", "yurt.tar.zst")).returncode, 0)
        self.assertTrue((self.dir / "site/index.html").is_file())

    def test_index_refuses_a_wheel_without_a_sha256(self):
        result = self.index(release("wheelhouse-yurt_9-1", WHEEL, digest=None))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("has no sha256", result.stderr)


if __name__ == "__main__":
    unittest.main()
