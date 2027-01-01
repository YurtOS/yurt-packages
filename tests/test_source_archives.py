"""tools/source_archives.py: the check before a build, and the archives it makes.

The upstream files and the yurt-ports checkout are local fixtures (file:// URLs), so nothing is
downloaded.
"""

from __future__ import annotations

import hashlib
import io
import os
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "source_archives.py"
TABLE = ROOT / "tools" / "source_archives.toml"
UPSTREAM = b"the upstream release"
EXTRA = b"another upstream file"
ENV = {**os.environ, "GIT_CONFIG_GLOBAL": str(ROOT / "tests" / "gitconfig"), "GIT_CONFIG_NOSYSTEM": "1"}


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def git(where: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    return subprocess.run(
        ["git", *identity, *args], cwd=where, env=ENV, check=True, capture_output=True, text=True
    ).stdout.strip()


class SourceArchivesTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.packages = self.tmp / "packages"
        self.packages.mkdir()
        self.out = self.tmp / "out"
        (self.tmp / "make-1.tar.gz").write_bytes(UPSTREAM)
        (self.tmp / "extra-2.zip").write_bytes(EXTRA)

        self.ports = self.tmp / "yurt-ports"
        self.port("make", "GPL-3.0-or-later", url=f"file://{self.tmp}/make-1.tar.gz")
        self.write("ports/make/scripts/build.sh", f'SHA={sha256(UPSTREAM)}\nsource "$REPO_ROOT/scripts/lib/a.sh"\n')
        self.write("scripts/lib/a.sh", '# scripts/other.sh reads this too\n# shellcheck source=scripts/lib/b.sh\nsource "$(dirname "$0")/b.sh"\n')
        self.write("scripts/lib/b.sh", "true\n")
        self.write("scripts/other.sh", "true\n")
        self.port("tool", "MIT")
        self.write("ports/tool/lock", "extra 2\n")
        self.port("plain", "MIT")
        git(self.tmp, "init", "-q", "yurt-ports")
        self.commit()

        self.table = self.tmp / "table.toml"
        self.set_table()

    def set_table(self, tool: str = "", more: str = "") -> None:
        tool = tool or (
            f'made_for = "extra 2\\n"\nfiles = [{{ url = "file://{self.tmp}/extra-2.zip", sha256 = "{sha256(EXTRA)}" }}]'
        )
        self.table.write_text(f'no_copyleft = [\n  "plain",\n]\n\n[make]\nports = ["make"]\n\n[tool]\n{tool}\n{more}')

    def write(self, path: str, text: str) -> None:
        (self.ports / path).parent.mkdir(parents=True, exist_ok=True)
        (self.ports / path).write_text(text)

    def port(self, name: str, license: str, url: str = "") -> None:
        self.write(f"ports/{name}/yurt-pack.toml", f'name = "{name}"\nversion = "1"\nbuild = "local"\nlicense = "{license}"\n')
        self.write(f"ports/{name}/port.toml", f'[source]\nurl = "{url}"\n' if url else "")

    def commit(self) -> None:
        git(self.ports, "add", "-A")
        git(self.ports, "commit", "-q", "-m", "x")

    def package(self, name: str, files: dict[str, bytes]) -> str:
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w") as tar:
            for path, data in files.items():
                member = tarfile.TarInfo(path)
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))
        data = subprocess.run(["zstd", "-q", "-c"], input=raw.getvalue(), check=True, capture_output=True).stdout
        (self.packages / f"{name}-1-yurt_1.yurtpkg").write_bytes(data)
        return sha256(data)

    def run_tool(self, *args: object) -> tuple[int, str]:
        result = subprocess.run(
            [sys.executable, str(TOOL), *map(str, args)], env=ENV, capture_output=True, text=True
        )
        return result.returncode, result.stdout + result.stderr

    def check(self, *names: str) -> tuple[int, str]:
        return self.run_tool("check", "--table", self.table, "--ports", self.ports, *names)

    def make(self, *names: str, releases: str = "make/1/yurt_1 tool/1/yurt_1 plain/1/yurt_1") -> tuple[int, str]:
        return self.run_tool(
            "make", "--table", self.table, "--ports", self.ports, "--releases", releases,
            "--packages", self.packages, "--out", self.out, *names,
        )

    def refused(self, result: tuple[int, str], *texts: str) -> None:
        self.assertNotEqual(result[0], 0, result[1])
        self.assertNotIn("Traceback", result[1])
        for text in texts:
            self.assertIn(text, result[1])

    def contents(self, name: str) -> dict[str, bytes]:
        top = f"{name}-1-yurt_1-source"
        with tarfile.open(self.out / f"{top}.tar.gz") as tar:
            return {m.name.removeprefix(f"{top}/"): tar.extractfile(m).read() for m in tar if m.isfile()}

    def test_check_accepts_what_the_table_matches(self) -> None:
        code, out = self.check("make", "tool", "plain")
        self.assertEqual(code, 0, out)

    def test_check_refuses_a_package_the_table_does_not_name(self) -> None:
        self.port("new", "MIT")
        self.commit()
        self.refused(self.check("new"), "new is not in", "table.toml")

    def test_check_refuses_a_copyleft_licence_in_no_copyleft(self) -> None:
        for license in ["MIT AND LGPL-2.1-only", "MPL-2.0"]:
            with self.subTest(license=license):
                self.port("plain", license)
                self.commit()
                self.refused(self.check("plain"), "table.toml:2", license)

    def test_check_names_the_line_to_update_when_the_recipe_moved_on(self) -> None:
        self.write("ports/tool/lock", "extra 3\n")
        self.commit()
        self.refused(self.check("tool"), "table.toml:9", "made_for", "files")

    def test_check_refuses_a_port_without_a_url_or_a_sha256(self) -> None:
        self.write("ports/make/scripts/build.sh", "true\n")
        self.commit()
        self.refused(self.check("make"), "ports/make", "sha256")
        self.write("ports/make/port.toml", "")
        self.commit()
        self.refused(self.check("make"), "ports/make", "url")

    def test_make_writes_the_source_and_the_recipe(self) -> None:
        package = self.package("make", {"usr/bin/make": b"x"})
        code, out = self.make("make")
        self.assertEqual(code, 0, out)
        files = self.contents("make")
        self.assertEqual(
            sorted(files),
            [
                "README.md", "SHA256SUMS", "recipe/ports/make/port.toml", "recipe/ports/make/scripts/build.sh",
                "recipe/ports/make/yurt-pack.toml", "recipe/scripts/lib/a.sh", "recipe/scripts/lib/b.sh",
                "upstream/make-1.tar.gz",
            ],
        )
        self.assertEqual(files["upstream/make-1.tar.gz"], UPSTREAM)
        sums = dict(reversed(line.split("  ")) for line in files["SHA256SUMS"].decode().splitlines())
        self.assertEqual(sums, {name: sha256(data) for name, data in files.items() if name != "SHA256SUMS"})
        readme = files["README.md"].decode()
        for text in [package, git(self.ports, "rev-parse", "HEAD"), f"file://{self.tmp}/make-1.tar.gz"]:
            self.assertIn(text, readme)

    def test_make_takes_the_recipe_from_the_commit_not_the_working_tree(self) -> None:
        self.package("make", {"x": b"x"})
        self.write("ports/make/build/leftover", "x")
        self.assertEqual(self.make("make")[0], 0)
        self.assertNotIn("recipe/ports/make/build/leftover", self.contents("make"))

    def test_make_writes_the_files_the_table_names(self) -> None:
        self.package("tool", {"x": b"x"})
        code, out = self.make("tool")
        self.assertEqual(code, 0, out)
        self.assertEqual(sorted(self.contents("tool")), ["README.md", "SHA256SUMS", "upstream/extra-2.zip"])

    def test_make_notes_every_package(self) -> None:
        shas = {name: self.package(name, {"x": b"x"}) for name in ("make", "plain")}
        self.assertEqual(self.make("make", "plain")[0], 0)
        self.assertEqual(sorted(p.name for p in self.out.iterdir()), ["make-1-yurt_1-source.tar.gz", "notes.md"])
        notes = (self.out / "notes.md").read_text()
        self.assertIn(f"| make-1-yurt_1 | `{shas['make']}` | make-1-yurt_1-source.tar.gz |", notes)
        self.assertIn(f"| plain-1-yurt_1 | `{shas['plain']}` | no copyleft part |", notes)

    def test_make_refuses_a_file_that_changed(self) -> None:
        for name, upstream in [("make", "make-1.tar.gz"), ("tool", "extra-2.zip")]:
            with self.subTest(name=name):
                self.package(name, {"x": b"x"})
                (self.tmp / upstream).write_bytes(b"changed")
                self.refused(self.make(name), upstream, sha256(b"changed"))
                self.assertFalse(list(self.out.glob("*.tar.gz")))

    def test_make_refuses_a_file_that_cannot_be_fetched(self) -> None:
        self.package("make", {"x": b"x"})
        (self.tmp / "make-1.tar.gz").unlink()
        self.refused(self.make("make"), "make-1.tar.gz")

    def test_make_refuses_a_missing_package(self) -> None:
        self.refused(self.make("make"), "make-1-yurt_1.yurtpkg")

    def test_make_refuses_a_package_the_plan_does_not_name(self) -> None:
        self.package("make", {"x": b"x"})
        self.refused(self.make("make", releases="plain/1/yurt_1"), "no single release of make")

    def test_make_refuses_another_version_than_the_plan_s(self) -> None:
        self.package("make", {"x": b"x"})
        self.refused(self.make("make", releases="make/2/yurt_1"), "make", "version 1", "the plan 2")

    def test_make_checks_the_source_a_package_carries_itself(self) -> None:
        self.set_table('in_package = ["usr/src/tool/", "usr/include/a.h"]')
        self.package("tool", {"usr/src/tool/main.c": b"x", "usr/include/a.h": b"x"})
        code, out = self.make("tool")
        self.assertEqual(code, 0, out)
        self.assertEqual([p.name for p in self.out.iterdir()], ["notes.md"])
        self.assertIn("in the package: usr/src/tool/, usr/include/a.h", (self.out / "notes.md").read_text())
        self.package("tool", {"usr/src/tool-other/main.c": b"x", "usr/include/a.h": b"x"})
        self.refused(self.make("tool"), "usr/src/tool/", "table.toml:9")

    def test_make_names_both_when_a_package_carries_a_part_of_its_source(self) -> None:
        files = f'files = [{{ url = "file://{self.tmp}/extra-2.zip", sha256 = "{sha256(EXTRA)}" }}]'
        self.set_table(f'in_package = ["usr/src/tool/"]\n{files}')
        self.package("tool", {"usr/src/tool/main.c": b"x"})
        code, out = self.make("tool")
        self.assertEqual(code, 0, out)
        self.assertIn("upstream/extra-2.zip", self.contents("tool"))
        self.assertIn("| tool-1-yurt_1-source.tar.gz; in the package: usr/src/tool/ |", (self.out / "notes.md").read_text())
        self.package("tool", {"x": b"x"})
        self.refused(self.make("tool"), "usr/src/tool/", "table.toml:9")

    def test_make_checks_the_text_a_package_must_contain(self) -> None:
        self.set_table('ports = ["make"]\ncontains = { "usr/share/list" = "certs 2026 " }')
        self.package("tool", {"usr/share/list": b"certs 2026 x\n"})
        self.assertEqual(self.make("tool")[0], 0)
        self.package("tool", {"usr/share/list": b"certs 2027 x\n"})
        self.refused(self.make("tool"), "usr/share/list", "table.toml:10")

    def test_make_fetches_the_commit_the_package_records(self) -> None:
        engine = self.tmp / "engine"
        engine.mkdir()
        git(engine, "init", "-q")
        (engine / "engine.c").write_text("one")
        git(engine, "add", "-A")
        git(engine, "commit", "-q", "-m", "one")
        commit = git(engine, "rev-parse", "HEAD")
        (engine / "engine.c").write_text("two")
        git(engine, "commit", "-q", "-a", "-m", "two")
        self.set_table(f"record = \"info\"\ngit = [{{ repo = 'file://{engine}', commit = 'engine=([0-9a-f]{{40}})' }}]")
        self.package("tool", {"info": f"engine={commit}\n".encode()})
        code, out = self.make("tool")
        self.assertEqual(code, 0, out)
        inner = self.contents("tool")[f"upstream/engine-{commit}.tar.gz"]
        with tarfile.open(fileobj=io.BytesIO(inner)) as tar:
            self.assertEqual(tar.extractfile(f"engine-{commit}/engine.c").read(), b"one")
        self.package("tool", {"info": b"nothing\n"})
        self.refused(self.make("tool"), "info", "table.toml:10")

    def test_make_says_where_the_record_has_unmodified_source(self) -> None:
        self.set_table('ports = ["make"]\nrecord = "info"\nunmodified = ["big_repo", "big"]')
        self.package("tool", {"info": b"big=12ab\nbig_repo=https://example.com/big.git\n"})
        code, out = self.make("tool")
        self.assertEqual(code, 0, out)
        self.assertIn("big_repo=https://example.com/big.git, big=12ab", self.contents("tool")["README.md"].decode())
        self.package("tool", {"info": b"big=12ab\n"})
        self.refused(self.make("tool"), "big_repo", "info", "table.toml:11")


class TableTest(unittest.TestCase):
    def test_the_table_names_exactly_the_packages_the_workflow_can_publish(self) -> None:
        workflow = yaml.safe_load((ROOT / ".github/workflows/publish-package.yml").read_text())
        options = set(workflow.get("on", workflow.get(True))["workflow_dispatch"]["inputs"]["package"]["options"])
        python_set = workflow["env"]["PACKAGES"].split("inputs.package == 'python-set' && '")[1].split("'")[0].split()
        self.assertIn("python-seal", python_set)
        table = tomllib.loads(TABLE.read_text())
        plain = table.pop("no_copyleft")
        self.assertEqual(sorted([*plain, *table]), sorted(options - {"python-set", "compiler-set", "list"} | set(python_set)))


if __name__ == "__main__":
    unittest.main()
