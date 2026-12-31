"""tools/r2_mirror.py against a small S3 server on localhost, and static checks of mirror.yml.

No test reaches the network. The request signature is checked against the examples Amazon publishes.
"""

from __future__ import annotations

import hashlib
import http.server
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.parse
from pathlib import Path

try:
    import yaml
except ImportError as error:  # fail loudly: the workflow tests must never be skipped
    raise ImportError("PyYAML is required for the workflow tests: pip install pyyaml==6.0.2") from error

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import r2_mirror  # noqa: E402

KEY_ID = "test-key-id"
SECRET = "test-secret-key"
IMMUTABLE = "public, max-age=31536000, immutable"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def etag(data: bytes) -> str:
    return f'"{hashlib.md5(data).hexdigest()}"'


class FakeS3(http.server.ThreadingHTTPServer):
    """One bucket: list (two keys a page), get, head and conditional put."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.objects: dict[str, dict] = {}
        self.log: list[tuple[str, str]] = []
        # key -> statuses to answer the next PUTs of it with; "lost" stores it and answers 503.
        self.fail: dict[str, list] = {}
        self.bad_signatures = 0

    def seed(self, key: str, body: bytes) -> None:
        self.objects[key] = {"body": body, "cache": None, "type": None}

    def puts(self) -> list[str]:
        return [key for method, key in self.log if method == "PUT"]


class Handler(http.server.BaseHTTPRequestHandler):
    server: FakeS3

    def log_message(self, *args: object) -> None:
        pass

    def answer(self, status: int, body: bytes = b"", **headers: str) -> None:
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def serve(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        path, _, query = self.path.partition("?")
        key = urllib.parse.unquote(path).removeprefix("/yurt-packages").removeprefix("/")
        self.server.log.append((self.command, key))
        if not self.signed(path, query, body):
            self.server.bad_signatures += 1
            return self.answer(403, b"<Error><Code>SignatureDoesNotMatch</Code></Error>")
        stored = self.server.objects.get(key)
        if self.command == "PUT":
            planned = self.server.fail.get(key) or [None]
            failure = planned.pop(0)
            if isinstance(failure, int):
                return self.answer(failure, b"<Error><Code>Planned</Code></Error>")
            match, none_match = self.headers.get("If-Match"), self.headers.get("If-None-Match")
            if (match and (not stored or etag(stored["body"]) != match)) or (none_match == "*" and stored):
                return self.answer(412, b"<Error><Code>PreconditionFailed</Code></Error>")
            assert match or none_match, "every put must be conditional"
            self.server.objects[key] = {
                "body": body,
                "cache": self.headers["Cache-Control"],
                "type": self.headers["Content-Type"],
            }
            return self.answer(503 if failure == "lost" else 200)
        if key == "":
            return self.list(dict(urllib.parse.parse_qsl(query)))
        if not stored:
            return self.answer(404, b"<Error><Code>NoSuchKey</Code></Error>")
        return self.answer(200, stored["body"], ETag=etag(stored["body"]))

    do_GET = do_HEAD = do_PUT = serve

    def signed(self, path: str, query: str, body: bytes) -> bool:
        """The signature must cover what really arrived, body included."""
        if self.headers["x-amz-content-sha256"] != sha256(body):
            return False
        names = re.search(r"SignedHeaders=([^,]+)", self.headers["Authorization"])[1].split(";")
        if self.command == "PUT" and not {"cache-control", "content-type"} <= set(names):
            return False
        expected = r2_mirror.authorization(
            self.command, path, query, {name: self.headers[name] for name in names}, KEY_ID, SECRET, "auto"
        )
        return self.headers["Authorization"] == expected

    def list(self, query: dict[str, str]) -> None:
        keys = sorted(self.server.objects)
        start = int(query.get("continuation-token", "0"))
        rows = "".join(
            f"<Contents><Key>{key}</Key><Size>{len(self.server.objects[key]['body'])}</Size>"
            f"<ETag>{etag(self.server.objects[key]['body']).replace(chr(34), '&quot;')}</ETag></Contents>"
            for key in keys[start : start + 2]
        )
        more = start + 2 < len(keys)
        tail = f"<NextContinuationToken>{start + 2}</NextContinuationToken>" if more else ""
        self.answer(
            200,
            f'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
            f"<IsTruncated>{str(more).lower()}</IsTruncated>{tail}{rows}</ListBucketResult>".encode(),
        )


class MirrorTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "repo"
        self.server = FakeS3()
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.archive = "artifacts/zlib/1.3/zlib-1.3-yurt_0.yurtpkg"
        self.write(self.archive, b"archive")
        self.write(self.archive + ".bundle", b"archive signature")
        self.write("README.md", b"not mirrored")
        self.write("dist/channel.toml", b"not mirrored")
        self.release(7)

    def write(self, path: str, data: bytes) -> None:
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

    def release(self, version: int) -> None:
        """What a Release commits: metadata, its copy, the index and both copies of its signature."""
        metadata = json.dumps({"name": "zlib", "release": version}).encode()
        self.metadata = f"packages/by-hash/{sha256(metadata)}.json"
        index = json.dumps({"index_version": version, "packages": {"zlib": {"url": self.metadata}}}).encode()
        self.index_bundle = f"index-bundles/{sha256(index)}.bundle"
        self.write("packages/zlib.json", metadata)
        self.write(self.metadata, metadata)
        self.write("index.json", index)
        for path in ("index.json.bundle", self.index_bundle):
            self.write(path, b"signature of %d" % version)

    def mirror(self) -> None:
        bucket = r2_mirror.Bucket(
            f"127.0.0.1:{self.server.server_port}", "yurt-packages", KEY_ID, SECRET, tls=False, pauses=(0, 0)
        )
        r2_mirror.mirror(self.root, bucket, log=lambda line: None)

    def assert_mirrored(self) -> None:
        for key in self.server.objects:
            self.assertEqual(self.server.objects[key]["body"], (self.root / key).read_bytes(), key)

    def test_first_run_uploads_everything_in_order(self) -> None:
        self.mirror()
        self.assertEqual(
            self.server.puts(),
            [
                self.archive,
                self.archive + ".bundle",
                self.metadata,
                self.index_bundle,
                "packages/zlib.json",
                "index.json.bundle",
                "index.json",
            ],
        )
        self.assert_mirrored()
        self.assertEqual(self.server.bad_signatures, 0)

    def test_cache_and_type_headers(self) -> None:
        self.mirror()
        cache = {key: entry["cache"] for key, entry in self.server.objects.items()}
        for key in (self.archive, self.metadata, self.index_bundle):
            self.assertEqual(cache.pop(key), IMMUTABLE, key)
        self.assertEqual(set(cache.values()), {"no-cache"})
        self.assertEqual(self.server.objects[self.archive]["type"], "application/octet-stream")
        self.assertEqual(self.server.objects["index.json"]["type"], "application/json")

    def test_the_wheels_go_before_their_page(self) -> None:
        wheel, page = "wheels/wheelhouse-3.14-1/demo-1.0-cp314-cp314-linux_wasm32.whl", "wheels/3.14/index.html"
        self.write(wheel, b"wheel")
        self.write(page, b"<!doctype html>")
        self.mirror()
        self.assertLess(self.server.puts().index(wheel), self.server.puts().index(page))
        stored = {key: (self.server.objects[key]["type"], self.server.objects[key]["cache"]) for key in (wheel, page)}
        # pip reads a page only when its type is HTML.
        self.assertEqual(stored[wheel], ("application/octet-stream", IMMUTABLE))
        self.assertEqual(stored[page], ("text/html; charset=utf-8", "no-cache"))

    def test_second_run_only_lists(self) -> None:
        self.mirror()
        self.server.log.clear()
        self.mirror()
        # Seven objects, two a page. Nothing is asked about any single object.
        self.assertEqual(self.server.log, [("GET", "")] * 4)

    def test_new_release_uploads_only_what_changed_and_deletes_nothing(self) -> None:
        self.mirror()
        old = {self.metadata, self.index_bundle}
        self.release(8)
        self.server.log.clear()
        self.mirror()
        self.assertEqual(
            self.server.puts(),
            [self.metadata, self.index_bundle, "packages/zlib.json", "index.json.bundle", "index.json"],
        )
        self.assertLessEqual(old, set(self.server.objects))
        self.assertEqual({method for method, _ in self.server.log}, {"GET", "PUT"})

    def test_an_older_or_different_index_never_replaces_the_mirrors(self) -> None:
        self.release(8)
        self.mirror()
        before = dict(self.server.objects)
        self.server.log.clear()
        self.release(7)
        with self.assertRaisesRegex(r2_mirror.MirrorError, "index_version 8"):
            self.mirror()
        self.write("index.json", b'{"index_version": 8, "packages": {}}')
        self.write(f"index-bundles/{sha256((self.root / 'index.json').read_bytes())}.bundle", b"signature of 7")
        with self.assertRaisesRegex(r2_mirror.MirrorError, "index_version 8"):
            self.mirror()
        self.assertEqual(self.server.puts(), [])
        self.assertEqual(self.server.objects, before)

    def test_an_index_that_changed_during_the_run_is_not_replaced(self) -> None:
        self.mirror()
        self.release(8)
        newer = b'{"index_version": 9, "packages": {}}'
        put = r2_mirror.Bucket.put

        def race(bucket, key, *args):
            if key == "index.json":
                self.server.seed("index.json", newer)
            return put(bucket, key, *args)

        r2_mirror.Bucket.put = race
        self.addCleanup(setattr, r2_mirror.Bucket, "put", put)
        with self.assertRaisesRegex(r2_mirror.MirrorError, "index.json"):
            self.mirror()
        self.assertEqual(self.server.objects["index.json"]["body"], newer)

    def test_a_changed_archive_is_refused_before_any_upload(self) -> None:
        self.server.seed(self.archive, b"other bytes")
        with self.assertRaisesRegex(r2_mirror.MirrorError, re.escape(self.archive)):
            self.mirror()
        self.assertEqual(self.server.puts(), [])

    def test_an_error_stops_the_run_and_the_next_run_finishes(self) -> None:
        self.server.fail[self.metadata] = [403]
        with self.assertRaisesRegex(r2_mirror.MirrorError, "403 Planned") as caught:
            self.mirror()
        self.assertNotIn(SECRET, str(caught.exception))
        self.assertEqual(self.server.puts()[-1], self.metadata)
        self.assertNotIn("index.json", self.server.objects)
        self.mirror()
        self.assertEqual(self.server.puts().count(self.archive), 1)
        self.assertEqual(self.server.puts()[-1], "index.json")

    def test_a_short_failure_is_tried_again(self) -> None:
        # "lost": the object was stored but the answer was not a success, so the second try
        # meets its own upload.
        self.server.fail = {"index.json.bundle": [503], "index.json": ["lost"]}
        self.mirror()
        self.assert_mirrored()
        self.server.fail = {"index.json": [500, 500, 500]}
        self.release(8)
        with self.assertRaisesRegex(r2_mirror.MirrorError, "500"):
            self.mirror()

    def test_a_bad_checkout_is_refused(self) -> None:
        self.write("index.json.bundle", b"signature of another index")
        with self.assertRaisesRegex(r2_mirror.MirrorError, "index.json.bundle"):
            self.mirror()
        self.release(7)
        (self.root / self.metadata).write_bytes(b"{}")
        with self.assertRaisesRegex(r2_mirror.MirrorError, "sha256"):
            self.mirror()
        self.release(7)
        (self.root / self.metadata).unlink()
        with self.assertRaisesRegex(r2_mirror.MirrorError, "missing"):
            self.mirror()
        self.release(7)
        (self.root / "packages/evil.json").symlink_to("/etc/hosts")
        with self.assertRaisesRegex(r2_mirror.MirrorError, "regular file"):
            self.mirror()
        self.assertEqual(self.server.log, [])


class SignatureTest(unittest.TestCase):
    """The examples of "Authenticating Requests: Using the Authorization Header" in Amazon's S3 API reference."""

    def signature(self, method: str, path: str, query: str, body: bytes = b"", **headers: str) -> str:
        signed = {
            "host": "examplebucket.s3.amazonaws.com",
            "x-amz-content-sha256": sha256(body),
            "x-amz-date": "20130524T000000Z",
            **{name.replace("_", "-"): value for name, value in headers.items()},
        }
        value = r2_mirror.authorization(
            method, path, query, signed, "AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY", "us-east-1"
        )
        return value.rpartition("Signature=")[2]

    def test_amazon_examples(self) -> None:
        self.assertEqual(
            self.signature("GET", "/test.txt", "", range="bytes=0-9"),
            "f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41",
        )
        self.assertEqual(
            self.signature("GET", "/", "max-keys=2&prefix=J"),
            "34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7",
        )
        self.assertEqual(
            self.signature(
                "PUT",
                "/test%24file.text",
                "",
                b"Welcome to Amazon S3.",
                date="Fri, 24 May 2013 00:00:00 GMT",
                x_amz_storage_class="REDUCED_REDUNDANCY",
            ),
            "98ad721746da40c64f1a55b78f14c238d841ea1380cd77a1b5971af0ece108bd",
        )


SECRETS = {
    "R2_ACCOUNT_ID": "0123456789abcdef0123456789abcdef",
    "R2_ACCESS_KEY_ID": "an-access-key",
    "R2_SECRET_ACCESS_KEY": "a-secret-key",
}


class WorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.text = (ROOT / ".github/workflows/mirror.yml").read_text()
        self.workflow = yaml.safe_load(self.text)
        self.job = self.workflow["jobs"]["mirror"]
        self.steps = self.job["steps"]

    def test_triggers(self) -> None:
        triggers = self.workflow[True]  # YAML 1.1 reads the key `on` as true
        self.assertEqual(set(triggers), {"workflow_run", "schedule", "workflow_dispatch"})
        self.assertEqual(
            triggers["workflow_run"], {"workflows": ["Release"], "types": ["completed"], "branches": ["main"]}
        )
        release = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())
        self.assertEqual(release["name"], "Release")
        self.assertRegex(triggers["schedule"][0]["cron"], r"^\d+ \d+ \* \* \*$")

    def test_only_main_and_one_run_at_a_time(self) -> None:
        for condition in (
            "github.repository == 'YurtOS/yurt-packages'",
            "github.ref == 'refs/heads/main'",
            "github.event.workflow_run.conclusion == 'success'",
            "github.event.workflow_run.head_branch == 'main'",
            "github.event.workflow_run.head_repository.full_name == 'YurtOS/yurt-packages'",
        ):
            self.assertIn(condition, self.job["if"])
        # On the job: a skipped run must not take a waiting one's place.
        self.assertNotIn("concurrency", self.workflow)
        self.assertEqual(self.job["concurrency"], {"group": "r2-mirror", "cancel-in-progress": False})
        self.assertEqual(self.job["environment"], "r2-mirror")
        checkout = next(step for step in self.steps if "actions/checkout" in step.get("uses", ""))
        self.assertEqual(checkout["with"], {"ref": "main", "persist-credentials": False})

    def test_permissions_pins_and_time_limit(self) -> None:
        self.assertEqual(self.workflow["permissions"], {})
        self.assertEqual(self.job["permissions"], {"contents": "read"})
        self.assertEqual(self.job["timeout-minutes"], 60)
        for step in self.steps:
            if "uses" in step:
                self.assertRegex(step["uses"], r"@[0-9a-f]{40}$")
        # Secrets reach the steps that need them through env only, never a command line.
        for step in self.steps:
            self.assertNotIn("${{", step.get("run", ""))
        self.assertEqual(
            sorted(re.findall(r"secrets\.(\w+)", self.text)), sorted(3 * [*SECRETS]), "three steps, three secrets"
        )

    def test_wheels_never_hold_up_the_packages(self) -> None:
        names = [step["name"] for step in self.steps]
        packages, wheels, upload = (
            names.index(name) for name in ("Upload what changed", "Add the Python wheels", "Upload the wheels")
        )
        self.assertLess(packages, wheels)
        self.assertLess(wheels, upload)
        self.assertEqual(self.steps[packages]["run"], self.steps[upload]["run"])
        self.assertEqual(self.steps[upload]["if"], "steps.setup.outputs.ready == 'true' && steps.wheels.outputs.tag != ''")

    def test_the_newest_wheel_release_is_the_highest_number(self) -> None:
        def chosen(*tags: str) -> str:
            with tempfile.TemporaryDirectory() as temp:
                for name, body in (("gh", f"[ $1 = release ] || printf '%s\\n' {' '.join(tags)}"), ("python3", ":")):
                    Path(temp, name).write_text(f"#!/bin/sh\n{body}\n")
                    Path(temp, name).chmod(0o755)
                output = Path(temp, "output")
                output.touch()
                step = next(step for step in self.steps if step["name"] == "Add the Python wheels")
                subprocess.run(
                    ["bash", "-c", step["run"]],
                    env={"PATH": f"{temp}:{os.environ['PATH']}", "GITHUB_OUTPUT": str(output), "GITHUB_REPOSITORY": "o/r"},
                    check=True,
                )
                return output.read_text()

        self.assertEqual(chosen("wheelhouse-3.14-9", "wheelhouse-3.14-10", "wheelhouse-3.14-2"), "tag=wheelhouse-3.14-10\n")
        self.assertEqual(chosen("wheelhouse-yurt_12-1", "wheelhouse-3.14-0", "wheelhouse-3.14-", "x"), "")

    def run_setup_check(self, secrets: dict[str, str]) -> tuple[str, str]:
        with tempfile.TemporaryDirectory() as temp:
            output, summary = Path(temp, "output"), Path(temp, "summary")
            output.touch()
            env = {"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(summary)}
            done = subprocess.run(
                ["bash", "-e", "-c", self.steps[0]["run"]],
                env={**env, **dict.fromkeys(SECRETS, ""), **secrets},
                capture_output=True,
                text=True,
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            return output.read_text(), done.stdout + done.stderr

    def test_a_missing_secret_ends_the_run_cleanly(self) -> None:
        self.assertEqual(self.run_setup_check(SECRETS)[0], "ready=true\n")
        for name in SECRETS:
            output, printed = self.run_setup_check({key: value for key, value in SECRETS.items() if key != name})
            self.assertEqual(output, "")
            self.assertIn("mirror is not set up", printed)
            self.assertIn(name, printed)
            for value in SECRETS.values():
                self.assertNotIn(value, printed)
        for step in self.steps[1:]:
            self.assertEqual(step["if"].split(" && ")[0], f"steps.{self.steps[0]['id']}.outputs.ready == 'true'")

    def test_the_command_line(self) -> None:
        self.assertEqual(self.steps[-1]["run"], "python3 -I tools/r2_mirror.py")
        for account in ("", "not an account id"):
            done = subprocess.run(
                [sys.executable, "-I", str(ROOT / "tools/r2_mirror.py")],
                env={"PATH": os.environ["PATH"], **SECRETS, "R2_ACCOUNT_ID": account},
                capture_output=True,
                text=True,
            )
            self.assertEqual(done.returncode, 1)
            self.assertIn("R2_ACCOUNT_ID", done.stdout + done.stderr)
            self.assertNotIn("Traceback", done.stderr)


if __name__ == "__main__":
    unittest.main()
