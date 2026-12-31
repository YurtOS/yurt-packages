"""tools/reference_lapack_pin.py, and where publish-package.yml runs it.

The Python set links the reference-lapack release pins/reference-lapack.json names instead of
building it. The pin must name a published release, the archive must have the pinned sha256,
record the pin's ports_sha and hold what numpy links, and what the release's build reads must be the
same as at that commit: its port, and the files it takes from the compiler packages, compared in
their published archives, which must be known to be built from the ports the two commits have. Any failure stops the run without unpacking anything.
"""

from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
import urllib.error
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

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
SITE = "https://packages.yurtos.com/"
ADVICE = "Publish reference-lapack"
# What the build reads of each compiler package, and a file next to it that it does not read.
COMPILERS = {
    "yurt-sdk-libs": {"usr/lib/yurt-sdk/include/stdio.h": b"stdio", "usr/lib/yurt-sdk/lib/libc.a": b"libc"},
    "clang": {
        "bin/clang-23": b"clang",
        "bin/llvm-ar": b"ar",
        "usr/lib/clang/23/include/stddef.h": b"stddef",
        "usr/share/doc/clang/LICENSE.TXT": b"license",
        "bin/lld": b"lld",
    },
    "flang": {
        "bin/flang": b"#!/bin/sh",
        "opt/yurt-flang/bin/flang": "-> flang-23",
        "opt/yurt-flang/bin/flang-23": b"flang",
        "opt/yurt-flang/usr/lib/clang/23/finclude/ieee_arithmetic.mod": b"mod",
        "opt/yurt-flang/bin/lld": b"lld",
    },
}
OLD, NEW = ("1.0.0", "yurt_1"), ("1.0.0", "yurt_2")


def manifest(name: str, version: str, build: str) -> str:
    return f'name = "{name}"\nversion = "{version}"\nbuild = "{build}"\n'


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True, text=True).stdout.strip()


def tarball(files: dict[str, bytes | str]) -> bytes:
    """A tar of files; a text "-> target" is a symbolic link, "=> target" a hard link."""
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as tar:
        for name, data in {"info/index.json": b"{}", **files}.items():
            member = tarfile.TarInfo(name)
            if isinstance(data, str):
                member.type = tarfile.SYMTYPE if data.startswith("->") else tarfile.LNKTYPE
                member.linkname, data = data[3:], b""
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    return raw.getvalue()


def zstd(data: bytes) -> bytes:
    return subprocess.run(["zstd", "-q", "-c"], input=data, check=True, capture_output=True).stdout


def yurtpkg(files: dict[str, bytes | str]) -> bytes:
    return zstd(tarball(files))


class Response(io.BytesIO):
    def __init__(self, url: str, data: bytes) -> None:
        super().__init__(data)
        self.url = url

    def geturl(self) -> str:
        return self.url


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
            (self.ports / "ports" / port / "yurt-pack.toml").write_text(manifest(port, *OLD))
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
        # packages.yurtos.com, by url.
        self.site: dict[str, bytes | Response] = {}
        self.failures: list[Exception] = []  # of the next downloads
        self.fetched: list[str] = []
        self.compilers: dict[str, list[dict]] = {}
        for port in COMPILERS:
            self.publish_compiler(port, OLD, {})
        for name, fake in (("urllib.request.urlopen", self.urlopen), ("time.sleep", lambda seconds: None)):
            patched = mock.patch(name, fake)
            patched.start()
            self.addCleanup(patched.stop)

    def urlopen(self, request, timeout: float) -> Response:
        self.assertGreater(timeout, 0)
        url = request.full_url
        # The site refuses Python's own.
        self.assertEqual(request.get_header("User-agent"), "yurt-packages")
        self.fetched.append(url)
        if self.failures:
            raise self.failures.pop(0)
        if url not in self.site:
            raise urllib.error.URLError("no such object")
        found = self.site[url]
        return Response(found.url, found.getvalue()) if isinstance(found, Response) else Response(url, found)

    def publish_compiler(self, port: str, release: tuple[str, str], changed: dict[str, bytes | str | None]) -> dict:
        """Publish port's release: COMPILERS' files with changed over them (None removes one)."""
        version, build = release
        data = yurtpkg({k: v for k, v in {**COMPILERS[port], **changed}.items() if v is not None})
        url = f"artifacts/{port}/{version}/{port}-{version}-{build}.yurtpkg"
        entry = {"version": version, "build": build, "url": url, "sha256": hashlib.sha256(data).hexdigest(),
                 "size": len(data), "yanked": False}
        self.site[SITE + url] = data
        versions = self.compilers.setdefault(port, [])
        versions[:] = [e for e in versions if e["build"] != build] + [entry]
        self.write_compiler(port)
        return entry

    def write_compiler(self, port: str) -> None:
        metadata = {"name": port, "versions": self.compilers[port]}
        (self.repo / "packages" / f"{port}.json").write_text(json.dumps(metadata))

    def bump(self, *ports: str) -> None:
        """yurt-ports moves these ports to NEW."""
        for port in ports:
            (self.ports / "ports" / port / "yurt-pack.toml").write_text(manifest(port, *NEW))
        git(self.ports, "commit", "-q", "-am", "new releases")

    def serve(self, entry: dict, data: bytes) -> None:
        """The published archive of a compiler release is data."""
        entry.update(size=len(data), sha256=hashlib.sha256(data).hexdigest())
        self.site[SITE + entry["url"]] = data
        self.write_compiler("flang")

    def change(self, port: str, text: str) -> None:
        """yurt-ports changes a port and keeps its release."""
        (self.ports / "ports" / port / "build.sh").write_text(text)
        git(self.ports, "add", ".")
        git(self.ports, "commit", "-q", "-m", f"{port} changed")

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

    def stage(self, main: str | None = "HEAD") -> tuple[int, str]:
        """Runs `stage`; main is where yurt-ports' origin/main is, None for no such branch."""
        if main:
            git(self.ports, "update-ref", "refs/remotes/origin/main", main)
        out = io.StringIO()
        argv = ["stage", "--repo-root", str(self.repo), "--ports", str(self.ports), "--dest", str(self.dest)]
        with redirect_stdout(out):
            code = reference_lapack_pin.main(argv)
        return code, out.getvalue()

    def assert_refused(self, *fragments: str, main: str | None = "HEAD", advice: bool | None = None) -> str:
        """The run is refused; advice says whether it asks for a new LAPACK."""
        code, out = self.stage(main)
        self.assertEqual(code, 1, out)
        self.assertTrue(out.startswith("::error::"), out)
        for fragment in fragments:
            self.assertIn(fragment, out)
        if advice is not None:
            self.assertEqual(ADVICE in out, advice, out)
        self.assertFalse(self.dest.exists(), "nothing is unpacked when a check fails")
        return out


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

    def test_an_unchanged_compiler_port_is_not_fetched(self) -> None:
        self.assertEqual(self.stage()[0], 0)
        self.assertEqual(self.fetched, [])

    def test_a_new_compiler_release_with_the_same_files_read_keeps_the_pin(self) -> None:
        self.publish_compiler("yurt-sdk-libs", NEW, {"usr/lib/yurt-sdk/lib/libc.a": b"fixed"})
        self.publish_compiler("clang", NEW, {"bin/lld": b"new"})
        self.publish_compiler("flang", NEW, {"opt/yurt-flang/bin/lld": None})
        self.bump(*COMPILERS)
        code, out = self.stage()
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.fetched), 6)
        self.assertTrue((self.dest / "usr/lib/liblapack.a").is_file())

    def test_refuses_when_a_file_the_build_reads_changed(self) -> None:
        self.bump(*COMPILERS)
        for port in COMPILERS:
            self.publish_compiler(port, NEW, {})
        for port, changed in (
            ("yurt-sdk-libs", {"usr/lib/yurt-sdk/include/stdio.h": b"new"}),
            ("yurt-sdk-libs", {"usr/lib/yurt-sdk/include/added.h": b""}),
            ("clang", {"bin/clang-23": b"new"}),
            ("clang", {"bin/llvm-ar": b"new"}),
            ("clang", {"usr/lib/clang/23/include/stddef.h": b"new"}),
            ("clang", {"usr/share/doc/clang/LICENSE.TXT": b"new"}),
            ("flang", {"bin/flang": b"new"}),
            ("flang", {"opt/yurt-flang/bin/flang": b"flang"}),
            ("flang", {"opt/yurt-flang/bin/flang-23": b"new"}),
            ("flang", {"opt/yurt-flang/usr/lib/clang/23/finclude/ieee_arithmetic.mod": b"new"}),
            ("flang", {"opt/yurt-flang/usr/lib/yurt-sdk/lib/clang/23/finclude/ieee_arithmetic.mod": b"mod"}),
        ):
            with self.subTest(port=port, changed=changed):
                self.publish_compiler(port, NEW, changed)
                self.assert_refused(f"{port} 1.0.0-yurt_1 and 1.0.0-yurt_2 differ", *changed, "Publish reference-lapack")
                self.publish_compiler(port, NEW, {})

    def test_refuses_a_compiler_port_that_changed_but_kept_its_release(self) -> None:
        for port in COMPILERS:
            with self.subTest(port=port):
                self.change(port, "# changed\n")
                self.assert_refused(f"{port} 1.0.0-yurt_1", f"2 trees of ports/{port}", self.built, advice=True)
                git(self.ports, "reset", "-q", "--hard", "HEAD~1")
        self.assertEqual(self.fetched, [])

    def test_refuses_a_release_that_may_be_built_from_another_tree(self) -> None:
        # LAPACK is built with the ports of its commit, not with the published archives, and the
        # archives here are equal: only yurt-ports' history shows that they may be of another tree.
        start = git(self.ports, "rev-parse", "HEAD")
        for port in COMPILERS:
            self.publish_compiler(port, NEW, {})
            with self.subTest("the old release, published after the pinned commit", port=port):
                self.change(port, "# changed\n")
                self.bump(port)
                self.assert_refused(f"{port} 1.0.0-yurt_1", f"2 trees of ports/{port}", advice=True)
            git(self.ports, "reset", "-q", "--hard", start)
            with self.subTest("the new release, published before this commit", port=port):
                self.bump(port)
                self.change(port, "# changed\n")
                self.assert_refused(f"{port} 1.0.0-yurt_2", f"2 trees of ports/{port}", advice=True)
            with self.subTest("the new release, published from a later commit of main", port=port):
                later = git(self.ports, "rev-parse", "HEAD")
                git(self.ports, "reset", "-q", "--hard", "HEAD~1")
                self.assert_refused(f"{port} 1.0.0-yurt_2", f"2 trees of ports/{port}", main=later, advice=True)
            git(self.ports, "reset", "-q", "--hard", start)
        self.assertEqual(self.fetched, [])

    def test_refuses_a_release_whose_other_tree_came_and_went_on_a_merged_branch(self) -> None:
        self.publish_compiler("clang", NEW, {})
        self.bump("clang")
        git(self.ports, "checkout", "-q", "-b", "side")
        self.change("clang", "# changed\n")
        git(self.ports, "revert", "--no-edit", "HEAD")
        git(self.ports, "checkout", "-q", "main")
        git(self.ports, "merge", "-q", "--no-ff", "-m", "merge", "side")
        self.assert_refused("clang 1.0.0-yurt_2", "2 trees of ports/clang", advice=True)

    def test_refuses_without_the_whole_history_of_main(self) -> None:
        self.publish_compiler("clang", NEW, {})
        self.bump("clang")
        self.assert_refused("history of yurt-ports main", main=None)
        (self.ports / ".git" / "shallow").write_text(git(self.ports, "rev-parse", "HEAD~1") + "\n")
        self.pin["ports_sha"] = git(self.ports, "rev-parse", "HEAD~1")
        self.write_pin()
        self.assert_refused("history of yurt-ports main")

    def test_refuses_a_port_without_a_readable_release(self) -> None:
        for text in (None, "not toml", 'version = "1.0.0"\n', 'version = "../x"\nbuild = "yurt_2"\n'):
            with self.subTest(text=text):
                path = self.ports / "ports" / "clang" / "yurt-pack.toml"
                path.unlink() if text is None else path.write_text(text)
                git(self.ports, "commit", "-q", "-am", "broken")
                self.assert_refused("ports/clang/yurt-pack.toml", advice=True)
                git(self.ports, "reset", "-q", "--hard", "HEAD~1")

    def test_refuses_an_unpublished_or_yanked_compiler_release(self) -> None:
        self.bump("flang")
        self.assert_refused("flang 1.0.0-yurt_2 is not published", "Publish flang first", advice=False)
        entry = self.publish_compiler("flang", NEW, {})
        for yanked in (True, None):  # None: the metadata does not say
            with self.subTest(yanked=yanked):
                entry["yanked"] = yanked
                if yanked is None:
                    del entry["yanked"]
                self.write_compiler("flang")
                self.assert_refused("flang 1.0.0-yurt_2 is yanked", advice=True)
        # The release of the pinned commit; it is looked up before anything is fetched.
        self.compilers["flang"] = []
        self.publish_compiler("flang", NEW, {})
        self.assert_refused("flang 1.0.0-yurt_1 is not published", advice=True)
        (self.repo / "packages" / "flang.json").unlink()
        self.assert_refused("reading packages/flang.json")
        self.assertEqual(self.fetched, [])

    def test_a_failed_download_is_tried_again(self) -> None:
        self.bump("clang")
        self.publish_compiler("clang", NEW, {})
        self.failures = [urllib.error.URLError("no route"), http.client.IncompleteRead(b"")]
        code, out = self.stage()
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.fetched), 4)

    def test_a_download_that_keeps_failing_does_not_ask_for_a_new_lapack(self) -> None:
        self.bump("clang")
        entry = self.publish_compiler("clang", NEW, {})
        url, data = SITE + entry["url"], self.site[SITE + entry["url"]]
        for served, reason in (
            (bytes([data[0] ^ 1]) + data[1:], "has sha256"),
            (data + b"x", "is not the published"),
            (data[:-1], "is not the published"),
            (Response("https://elsewhere.test/x", data), "redirected"),
            (None, "no such object"),
        ):
            with self.subTest(reason=reason):
                self.fetched.clear()
                if served is None:
                    del self.site[url]
                else:
                    self.site[url] = served
                self.assert_refused(reason, "could not be downloaded", "Run this again", advice=False)
                self.assertEqual(self.fetched.count(url), 3)

    def test_refuses_a_download_that_takes_too_long_or_is_too_large(self) -> None:
        self.bump("clang")
        self.publish_compiler("clang", NEW, {})
        with mock.patch.object(reference_lapack_pin, "DOWNLOAD_SECONDS", -1):
            self.assert_refused("took longer than", "Run this again", advice=False)
        with mock.patch.object(reference_lapack_pin, "MAX_ARCHIVE", 10):
            self.assert_refused("size")
        with mock.patch.object(reference_lapack_pin, "MAX_UNPACKED", 1000):
            self.assert_refused("unpacks to more than 1000 bytes")

    def test_refuses_an_archive_it_cannot_compare(self) -> None:
        self.bump("flang")
        for changed, reason in (
            ({"bin/flang": None}, "has no bin/flang"),
            ({"opt/yurt-flang/bin/flang": "-> lld"}, "outside what is compared"),
            ({"opt/yurt-flang/bin/flang": "-> /bin/clang"}, "outside what is compared"),
            ({"opt/yurt-flang/bin/flang": "=> opt/yurt-flang/bin/flang-23"}, "is not a file or a symbolic link"),
            ({"usr/../bin/flang": b"other"}, "unexpected name"),
        ):
            with self.subTest(changed=changed):
                self.publish_compiler("flang", NEW, changed)
                self.assert_refused(reason, advice=True)

    def test_refuses_a_damaged_archive(self) -> None:
        self.bump("flang")
        entry = self.publish_compiler("flang", NEW, {})
        # A complete tar whose last files are not compared, so that only the damage can be the reason.
        whole = tarball({**COMPILERS["flang"], "usr/share/a": b"", "usr/share/b": b""})
        header = whole.index(b"usr/share/a\0")
        end = header + 1024
        twice = whole[:header] + tarball({"bin/flang": b"#!/bin/sh"})[1024:]
        packed = zstd(whole)
        for name, data, reason in (
            ("not zstd", b"not zstd", "does not decompress"),
            ("zstd's checksum", packed[:-1] + bytes([packed[-1] ^ 1]), "does not decompress"),
            ("cut in a file", zstd(whole[:700]), ""),
            ("cut after a file", zstd(whole[:header]), "ends early or is damaged"),
            ("a damaged header in the middle", zstd(whole[:header] + b"X" + whole[header + 1 :]), "damaged"),
            ("a damaged last header", zstd(whole[: end - 512] + b"X" + whole[end - 511 :]), "damaged"),
            ("data after the end", zstd(whole + b"x"), "damaged"),
            ("a name twice", zstd(twice), "unexpected name 'bin/flang'"),
        ):
            with self.subTest(name):
                self.serve(entry, data)
                self.assert_refused("flang-1.0.0-yurt_2.yurtpkg", reason, advice=True)
        self.serve(entry, packed)
        self.assertEqual(self.stage()[0], 0, "the archive without damage is accepted")

    def test_the_yurt_cli_and_image_pins_are_not_compared(self) -> None:
        # They only run the build: eight releases over four CLIs and three images show no trace of them.
        (self.ports / ".github").mkdir()
        (self.ports / ".github" / "ci-pins.env").write_text("YURT_CLI_SHA256=new\nIMAGE_RELEASE=new\n")
        git(self.ports, "add", ".")
        git(self.ports, "commit", "-q", "-m", "a new CLI and image")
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
        self.assertEqual(staged["if"], "inputs.package == 'python-set'")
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
            self.assertEqual(self.step(name)["if"], "inputs.package == 'reference-lapack'", name)


if __name__ == "__main__":
    unittest.main()
