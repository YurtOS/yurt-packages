"""Tests of tools/repo_signing.py: index regeneration, the signing plan and the bundle check.

The bundles here are synthetic: a self-signed certificate that carries the Fulcio identity
extensions, in the Sigstore bundle v0.3 layout cosign v3 writes. They exercise the shape,
digest and identity checks. The cryptographic checks (certificate chain, signature,
transparency log) belong to `cosign verify-blob`, which `check --cosign` runs; here a stub
stands in for it.

Needs `cryptography` (CI installs cryptography==50.0.0).
"""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import importlib.util
import json
import os
import stat
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "repo_signing.py"
LEGACY = ROOT / "tools" / "legacy_placeholder_bundles.txt"

spec = importlib.util.spec_from_file_location("repo_signing", TOOL)
rs = importlib.util.module_from_spec(spec)
assert spec.loader is not None
sys.modules["repo_signing"] = rs  # dataclasses look the module up while it loads
spec.loader.exec_module(rs)

SUBJECT = rs.SUBJECT
ISSUER = rs.ISSUER


def der_utf8(text: str) -> bytes:
    raw = text.encode()
    assert len(raw) < 128
    return bytes([0x0C, len(raw)]) + raw


def certificate(subject: str = SUBJECT, issuer: str | None = ISSUER, issuer_v1: str | None = None) -> bytes:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.ORGANIZATION_NAME, "sigstore.dev")])
    now = dt.datetime.now(dt.timezone.utc)
    builder = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([]))
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + dt.timedelta(minutes=10))
        .add_extension(
            x509.SubjectAlternativeName([x509.UniformResourceIdentifier(subject)]), critical=True
        )
    )
    if issuer is not None:
        builder = builder.add_extension(
            x509.UnrecognizedExtension(x509.ObjectIdentifier(rs.OID_ISSUER_V2), der_utf8(issuer)),
            critical=False,
        )
    if issuer_v1 is not None:
        builder = builder.add_extension(
            x509.UnrecognizedExtension(x509.ObjectIdentifier(rs.OID_ISSUER_V1), issuer_v1.encode()),
            critical=False,
        )
    return builder.sign(key, hashes.SHA256()).public_bytes(serialization.Encoding.DER)


def fake_signature(payload: bytes, subject: str = SUBJECT, issuer: str = ISSUER) -> str:
    """What the fake cosign below signs and verifies: bound to the payload and the identity."""
    return base64.b64encode(hashlib.sha256(f"fake-cosign|{subject}|{issuer}|".encode() + payload).digest()).decode()


def bundle(payload: bytes, **overrides) -> dict:
    cert = overrides.pop("cert", None) or certificate()
    signer = overrides.pop("signer", (SUBJECT, ISSUER))
    data = {
        "mediaType": rs.MEDIA_TYPE,
        "verificationMaterial": {
            "certificate": {"rawBytes": base64.b64encode(cert).decode()},
            "tlogEntries": [
                {
                    "logIndex": "1",
                    "logId": {"keyId": "wNI9atQGlz+VWfO6LRygH4QUfY/8W4RFwiT5i5WRgB0="},
                    "kindVersion": {"kind": "hashedrekord", "version": "0.0.1"},
                    "integratedTime": "1792703036",
                    "inclusionPromise": {"signedEntryTimestamp": "AAAA"},
                    "inclusionProof": {"logIndex": "1", "rootHash": "AAAA", "treeSize": "2", "hashes": [], "checkpoint": {"envelope": "x"}},
                    "canonicalizedBody": "AAAA",
                }
            ],
        },
        "messageSignature": {
            "messageDigest": {
                "algorithm": "SHA2_256",
                "digest": base64.b64encode(hashlib.sha256(payload).digest()).decode(),
            },
            "signature": fake_signature(payload, *signer),
        },
    }
    data.update(overrides)
    return data


def encode(value: dict) -> bytes:
    return json.dumps(value).encode()


class BundleProblemTest(unittest.TestCase):
    payload = b'{"schema": 1}\n'

    def test_valid_bundle_passes(self) -> None:
        self.assertIsNone(rs.bundle_problem(encode(bundle(self.payload)), self.payload))

    def test_fulcio_v1_issuer_extension_is_read(self) -> None:
        cert = certificate(issuer=None, issuer_v1=ISSUER)
        self.assertIsNone(rs.bundle_problem(encode(bundle(self.payload, cert=cert)), self.payload))

    def test_rejections(self) -> None:
        payload = self.payload
        good = bundle(payload)
        cases = {
            "placeholder": rs.PLACEHOLDER,
            "empty": b"",
            "not an object": b"[]",
            "v0.2 media type": encode({**good, "mediaType": "application/vnd.dev.sigstore.bundle+json;version=0.2"}),
            "dsse": encode({**{k: v for k, v in good.items() if k != "messageSignature"}, "dsseEnvelope": {}}),
            "dsse and message": encode({**good, "dsseEnvelope": {}}),
            "sha512": encode({**good, "messageSignature": {**good["messageSignature"], "messageDigest": {"algorithm": "SHA2_512", "digest": good["messageSignature"]["messageDigest"]["digest"]}}}),
            "other payload": encode(bundle(b"other")),
            "no signature": encode({**good, "messageSignature": {**good["messageSignature"], "signature": ""}}),
            "no tlog": encode({**good, "verificationMaterial": {**good["verificationMaterial"], "tlogEntries": []}}),
            "no proof": encode({**good, "verificationMaterial": {**good["verificationMaterial"], "tlogEntries": [{**good["verificationMaterial"]["tlogEntries"][0], "inclusionProof": None}]}}),
            "rekor v2 entry": encode({**good, "verificationMaterial": {**good["verificationMaterial"], "tlogEntries": [{**good["verificationMaterial"]["tlogEntries"][0], "kindVersion": {"kind": "hashedrekord", "version": "0.0.2"}}]}}),
            "public key, no certificate": encode({**good, "verificationMaterial": {**good["verificationMaterial"], "certificate": None, "publicKey": {"hint": "x"}}}),
            "wrong subject": encode(bundle(payload, cert=certificate(subject=SUBJECT.replace("refs/heads/main", "refs/heads/dev")))),
            "publish-package subject": encode(bundle(payload, cert=certificate(subject=SUBJECT.replace("release.yml", "publish-package.yml")))),
            "wrong issuer": encode(bundle(payload, cert=certificate(issuer="https://accounts.google.com"))),
            "no issuer": encode(bundle(payload, cert=certificate(issuer=None))),
            "garbage certificate": encode({**good, "verificationMaterial": {**good["verificationMaterial"], "certificate": {"rawBytes": "AAAA"}}}),
        }
        for name, data in cases.items():
            with self.subTest(name):
                self.assertIsNotNone(rs.bundle_problem(data, payload))

    def test_tampered_payload_is_rejected(self) -> None:
        data = encode(bundle(self.payload))
        for payload in [self.payload + b"\n", self.payload[:-1], b""]:
            self.assertEqual(rs.bundle_problem(data, payload), "message digest does not match the payload")


FIXTURES = Path(__file__).resolve().parent / "fixtures" / "sigstore"
GORELEASER_SUBJECT = "https://github.com/goreleaser/goreleaser/.github/workflows/release.yml@refs/tags/v2.19.0"


class RealBundleTest(unittest.TestCase):
    """A real GitHub Actions keyless bundle from cosign v3.0.6 (see fixtures/sigstore/README.md)."""

    payload = (FIXTURES / "goreleaser-v2.19.0-checksums.txt").read_bytes()
    bundle = (FIXTURES / "goreleaser-v2.19.0-checksums.txt.sigstore.json").read_bytes()

    def test_accepted_for_its_own_identity(self) -> None:
        with mock.patch.object(rs, "SUBJECT", GORELEASER_SUBJECT):
            self.assertIsNone(rs.bundle_problem(self.bundle, self.payload))

    def test_rejected_for_the_yurt_packages_identity(self) -> None:
        self.assertEqual(
            rs.bundle_problem(self.bundle, self.payload),
            f"certificate subject is ['{GORELEASER_SUBJECT}'], expected {SUBJECT}",
        )

    def test_rejected_for_another_payload(self) -> None:
        with mock.patch.object(rs, "SUBJECT", GORELEASER_SUBJECT):
            self.assertEqual(
                rs.bundle_problem(self.bundle, self.payload + b"\n"),
                "message digest does not match the payload",
            )


def write_package(root: Path, name: str, versions: list[tuple[str, str, bytes]]) -> None:
    records = []
    for version, build, data in versions:
        rel = f"artifacts/{name}/{version}/{name}-{version}-{build}.yurtpkg"
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
        records.append(
            {
                "version": version,
                "build": build,
                "url": rel,
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
                "signing": {"subject": SUBJECT, "issuer": ISSUER},
                "depends": [],
                "yanked": False,
            }
        )
    (root / "packages").mkdir(exist_ok=True)
    (root / "packages" / f"{name}.json").write_bytes(rs.dump_json({"name": name, "versions": records}))


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), "-c", "maintenance.auto=false", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


# Who commits to main: Publish Package's push (the writer app) commits as the
# Actions bot; a merged pull request lands as a squash commit GitHub commits.
BOT = ("github-actions[bot]", "41898282+github-actions[bot]@users.noreply.github.com")
SQUASH = ("GitHub", "noreply@github.com")


def commit_as(root: Path, committer: tuple[str, str], message: str) -> None:
    env = dict(os.environ, GIT_COMMITTER_NAME=committer[0], GIT_COMMITTER_EMAIL=committer[1])
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(root), "-c", "maintenance.auto=false", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "-m", message],
        check=True,
        capture_output=True,
        env=env,
    )


FAKE_COSIGN = None  # set in RepoTest.setUpClass


class RepoTest(unittest.TestCase):
    """A git repository shaped like yurt-packages main before the first Release run."""

    A = "artifacts/busybox/1.37.0/busybox-1.37.0-yurt_0.yurtpkg"
    B = "artifacts/busybox/1.37.0/busybox-1.37.0-yurt_1.yurtpkg"
    C = "artifacts/zsh/5.9.0/zsh-5.9.0-yurt_0.yurtpkg"

    @classmethod
    def setUpClass(cls) -> None:
        cls.bin = tempfile.TemporaryDirectory()
        script = Path(cls.bin.name, "cosign")
        script.write_text(f"#!/bin/sh\nexec '{sys.executable}' '{Path(__file__).resolve()}' --fake-cosign \"$@\"\n")
        script.chmod(0o755)
        cls.cosign = str(script)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.bin.cleanup()

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        git(self.root, "init", "-q", "-b", "main")
        write_package(self.root, "zsh", [("5.9.0", "yurt_0", b"zsh archive")])
        write_package(self.root, "busybox", [("1.37.0", "yurt_0", b"busybox"), ("1.37.0", "yurt_1", b"busybox 1")])
        index = {
            "schema": 1,
            "index_version": 17,
            "generated_at": "2026-09-22T06:12:06Z",
            "expires_at": "2026-09-29T06:12:06Z",
            "packages": {},
        }
        for name in ["busybox", "zsh"]:
            data = (self.root / "packages" / f"{name}.json").read_bytes()
            index["packages"][name] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "url": f"packages/{name}.json"}
        (self.root / "index.json").write_bytes(rs.dump_json(index))
        (self.root / "index.json.bundle").write_bytes(rs.PLACEHOLDER)
        for rel in [self.A, self.B]:  # C has no bundle, like pkg-0.1.1-2 on main
            (self.root / f"{rel}.bundle").write_bytes(rs.PLACEHOLDER)
        self.legacy_path = self.root / "legacy.txt"
        self.legacy_path.write_text(
            "# header\n" + "".join(f"{rel}.bundle {self.sha(rel)}\n" for rel in [self.A, self.B, self.C])
        )
        self.commit("seed")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def sha(self, rel: str) -> str:
        return hashlib.sha256((self.root / rel).read_bytes()).hexdigest()

    def commit(self, message: str) -> None:
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "--allow-empty", "-m", message)

    def legacy(self) -> dict[str, str]:
        return rs.read_legacy(self.legacy_path)

    def sign(self, rel: str, signer: tuple[str, str] = (SUBJECT, ISSUER)) -> None:
        payload = (self.root / rel).read_bytes()
        (self.root / f"{rel}.bundle").write_bytes(encode(bundle(payload, signer=signer)))

    def name_index_bundle(self) -> Path:
        """Copy index.json.bundle to the path named by the hash of index.json."""
        path = self.root / f"index-bundles/{self.sha('index.json')}.bundle"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes((self.root / "index.json.bundle").read_bytes())
        return path

    def release(self, now: str = "2026-10-26T00:00:00Z") -> None:
        """What release.yml does, with the fake cosign."""
        to_sign = rs.plan(self.root, self.legacy(), self.cosign)
        rs.regenerate_index(self.root, rs.parse_time(now), self.legacy(), self.cosign)
        for rel in to_sign:
            self.sign(rel)
        self.sign("index.json")
        self.name_index_bundle()
        result = rs.check(self.root, {}, self.cosign)
        self.assertEqual(result.problems, [])
        self.assertEqual((result.legacy, result.pending), (0, 0))
        rs.prune_legacy(self.root, self.legacy_path)
        self.commit("release")

    def publish(
        self, build: str, data: bytes, committer: tuple[str, str] = BOT, message: str = "chore: publish busybox"
    ) -> str:
        """What Publish Package commits: the archive and its metadata, no bundle, no index.
        Another committer or message makes it what a merged pull request would land."""
        package = json.loads((self.root / "packages" / "busybox.json").read_bytes())
        versions = [(v["version"], v["build"], (self.root / v["url"]).read_bytes()) for v in package["versions"]]
        write_package(self.root, "busybox", versions + [("1.37.0", build, data)])
        commit_as(self.root, committer, message)
        return f"artifacts/busybox/1.37.0/busybox-1.37.0-{build}.yurtpkg"

    def problems(self, legacy: dict[str, str] | None = None) -> list[str]:
        return rs.check(self.root, self.legacy() if legacy is None else legacy, self.cosign).problems

    # before the first signed index

    def test_first_run_state_checks_clean(self) -> None:
        result = rs.check(self.root, self.legacy(), self.cosign)
        self.assertEqual(result.problems, [])
        self.assertIsNone(result.anchor)
        self.assertEqual((result.valid, result.legacy, result.pending), (0, 4, 0))
        self.assertEqual(rs.plan(self.root, self.legacy(), self.cosign), [self.A, self.B, self.C])

    def test_legacy_entry_is_pinned_to_its_archive_bytes(self) -> None:
        (self.root / self.A).write_bytes(b"swapped")
        write_package(self.root, "busybox", [("1.37.0", "yurt_0", b"swapped"), ("1.37.0", "yurt_1", b"busybox 1")])
        self.commit("swap a legacy archive")
        self.assertEqual(len(self.problems()), 1)
        self.assertIn("the legacy entry pins sha256", self.problems()[0])
        with self.assertRaisesRegex(rs.SigningError, "refusing to sign"):
            rs.plan(self.root, self.legacy(), self.cosign)

    def test_placeholder_needs_a_legacy_entry(self) -> None:
        # Without its legacy entry C is pending, and the seed commit that added
        # it is no Publish Package commit.
        problems = self.problems({})
        self.assertEqual(
            problems[:2],
            [f"{self.A}.bundle: not a JSON Sigstore bundle", f"{self.B}.bundle: not a JSON Sigstore bundle"],
        )
        self.assertEqual(len(problems), 3, problems)
        self.assertIn(f"{self.C}: not a Publish Package archive", problems[2])
        self.assertIn("has 0 parents, a publish has one", problems[2])

    # the first release

    def test_first_release_signs_everything_and_empties_the_legacy_list(self) -> None:
        self.release()
        self.assertEqual(self.legacy_path.read_text(), "# header\n")
        result = rs.check(self.root, {}, self.cosign)
        self.assertEqual(result.problems, [])
        self.assertIsNotNone(result.anchor)
        self.assertEqual(result.anchor.index_version, 18)
        self.assertEqual((result.valid, result.legacy, result.pending), (4, 0, 0))
        self.assertEqual(rs.plan(self.root, {}, self.cosign), [])

    # F1: no re-sign of a release the signed index lists

    def test_swapped_archive_with_updated_record_and_deleted_bundle_is_refused(self) -> None:
        self.release()
        (self.root / f"{self.A}.bundle").unlink()
        write_package(self.root, "busybox", [("1.37.0", "yurt_0", b"evil"), ("1.37.0", "yurt_1", b"busybox 1")])
        self.commit("swap busybox yurt_0")
        problems = self.problems({})
        self.assertEqual(len(problems), 1)
        self.assertIn("changed after it was signed", problems[0])
        with self.assertRaisesRegex(rs.SigningError, "refusing to sign"):
            rs.plan(self.root, {}, self.cosign)
        with self.assertRaisesRegex(rs.SigningError, "refusing to regenerate"):
            rs.regenerate_index(self.root, rs.parse_time("2026-10-27T00:00:00Z"), {}, self.cosign)

    def test_deleting_a_signed_bundle_is_refused(self) -> None:
        self.release()
        (self.root / f"{self.A}.bundle").unlink()
        self.commit("delete a bundle")
        self.assertEqual(self.problems({}), [f"{self.A}.bundle: deleted after ('busybox', '1.37.0', 'yurt_0') was signed"])
        with self.assertRaises(rs.SigningError):
            rs.plan(self.root, {}, self.cosign)

    def test_each_index_keeps_the_signature_named_by_its_hash(self) -> None:
        self.release()
        first = (self.root / "index.json").read_bytes()
        self.publish("yurt_2", b"busybox 2")
        self.release("2026-10-27T00:00:00Z")
        self.assertNotEqual((self.root / "index.json").read_bytes(), first)
        for index in [first, (self.root / "index.json").read_bytes()]:
            named = self.root / f"index-bundles/{hashlib.sha256(index).hexdigest()}.bundle"
            self.assertIsNone(rs.verify(named.read_bytes(), index, rs.open_cosign(self.cosign)))
        self.assertEqual(self.problems({}), [])

    def test_a_hash_named_bundle_that_is_not_its_index_s_signature_is_refused(self) -> None:
        self.release()
        first = self.root / f"index-bundles/{self.sha('index.json')}.bundle"
        self.publish("yurt_2", b"busybox 2")
        self.release("2026-10-27T00:00:00Z")
        good = first.read_bytes()
        first.write_bytes((self.root / "index.json.bundle").read_bytes())  # another index's signature
        name = first.relative_to(self.root).as_posix()
        self.assertEqual(self.problems({}), [f"{name}: not the signature of the signed index it is named after"])
        first.unlink()
        first.symlink_to("../index.json.bundle")
        self.assertEqual(self.problems({}), [f"{name}: not the signature of the signed index it is named after"])
        first.unlink()
        self.assertEqual(self.problems({}), [])  # an old one may be deleted
        for name in [f"index-bundles/{'0' * 64}.bundle", "index-bundles/notes.bundle", f"index-bundles/x/{first.name}"]:
            with self.subTest(name=name):
                (self.root / name).parent.mkdir(exist_ok=True)
                (self.root / name).write_bytes(good)
                self.assertEqual(self.problems({}), [f"{name}: not the signature of the signed index it is named after"])
                (self.root / name).unlink()

    def test_moving_a_signed_archive_under_a_new_release_name_is_refused(self) -> None:
        self.release()
        package = json.loads((self.root / "packages" / "busybox.json").read_bytes())
        package["versions"][0]["build"] = "yurt_9"  # same url, new key
        (self.root / "packages" / "busybox.json").write_bytes(rs.dump_json(package))
        (self.root / f"{self.A}.bundle").unlink()
        self.commit("rename a release")
        self.assertEqual(len(self.problems({})), 1)
        self.assertIn("already signed as", self.problems({})[0])

    def test_a_new_release_is_pending_and_gets_signed(self) -> None:
        self.release()
        new = self.publish("yurt_2", b"busybox 2")
        result = rs.check(self.root, {}, self.cosign)
        self.assertEqual(result.problems, [])
        self.assertEqual((result.valid, result.pending), (4, 1))
        self.assertEqual(rs.plan(self.root, {}, self.cosign), [new])
        self.release("2026-10-27T00:00:00Z")
        self.assertEqual(rs.check(self.root, {}, self.cosign).anchor.index_version, 19)
        # Signed now, so a deleted bundle is refused.
        (self.root / f"{new}.bundle").unlink()
        self.assertIn("deleted after", self.problems({})[0])

    # Only an archive a Publish Package run on main produced is signed

    def assert_refused(self, rel: str, reason: str) -> None:
        problems = self.problems({})
        self.assertEqual(len(problems), 1, problems)
        self.assertIn(f"{rel}: not a Publish Package archive", problems[0])
        self.assertIn(reason, problems[0])
        with self.assertRaisesRegex(rs.SigningError, "refusing to sign"):
            rs.plan(self.root, {}, self.cosign)

    def test_a_publish_naming_several_packages_is_pending(self) -> None:
        self.release()
        new = self.publish("yurt_2", b"busybox 2", message="chore: publish zsh, busybox")
        self.assertEqual(rs.plan(self.root, {}, self.cosign), [new])

    def test_an_archive_a_pull_request_adds_is_refused(self) -> None:
        self.release()
        new = self.publish("yurt_2", b"busybox 2", committer=SQUASH, message="Add busybox yurt_2")
        self.assert_refused(new, "committed by GitHub <noreply@github.com>")

    def test_a_pull_request_with_the_publish_message_is_refused(self) -> None:
        self.release()
        new = self.publish("yurt_2", b"busybox 2", committer=SQUASH, message="chore: publish busybox")
        self.assert_refused(new, "committed by GitHub")

    def test_a_publish_commit_of_another_package_is_refused(self) -> None:
        self.release()
        new = self.publish("yurt_2", b"busybox 2", message="chore: publish zsh")
        self.assert_refused(new, "is not 'chore: publish' of busybox")

    def test_a_publish_message_with_a_body_is_refused(self) -> None:
        self.release()
        new = self.publish("yurt_2", b"busybox 2", message="chore: publish busybox\n\nmore")
        self.assert_refused(new, "is not 'chore: publish' of busybox")

    def test_a_publish_commit_merged_from_a_branch_is_refused(self) -> None:
        # A merge commit brings in the branch's commits as they are: their
        # committer and message prove nothing about who pushed them. The merge
        # itself touches the archive too.
        self.release()
        git(self.root, "checkout", "-q", "-b", "side")
        new = self.publish("yurt_2", b"busybox 2")
        git(self.root, "checkout", "-q", "main")
        git(self.root, "merge", "-q", "--no-ff", "-m", "Merge branch side", "side")
        self.assert_refused(new, "2 commits touch it")

    def test_an_archive_changed_after_its_publish_is_refused(self) -> None:
        self.release()
        new = self.publish("yurt_2", b"busybox 2")
        package = json.loads((self.root / "packages" / "busybox.json").read_bytes())
        (self.root / new).write_bytes(b"swapped")
        package["versions"][-1].update(sha256=hashlib.sha256(b"swapped").hexdigest(), size=len(b"swapped"))
        (self.root / "packages" / "busybox.json").write_bytes(rs.dump_json(package))
        commit_as(self.root, SQUASH, "chore: publish busybox")
        self.assert_refused(new, "2 commits touch it")

    def test_a_record_relabelled_after_its_publish_is_refused(self) -> None:
        self.release()
        new = self.publish("yurt_2", b"busybox 2")
        package = json.loads((self.root / "packages" / "busybox.json").read_bytes())
        package["versions"][-1]["version"] = "9.9.9"
        (self.root / "packages" / "busybox.json").write_bytes(rs.dump_json(package))
        commit_as(self.root, SQUASH, "Relabel busybox")
        self.assert_refused(new, "record differs from the one commit")

    def test_an_unsigned_archive_before_the_first_release_needs_its_publish_too(self) -> None:
        new = self.publish("yurt_2", b"busybox 2", committer=SQUASH, message="Add busybox")
        problems = self.problems()
        self.assertEqual(len(problems), 1, problems)
        self.assertIn(f"{new}: not a Publish Package archive", problems[0])

    def test_a_pending_placeholder_is_refused(self) -> None:
        self.release()
        new = self.publish("yurt_2", b"busybox 2")
        (self.root / f"{new}.bundle").write_bytes(rs.PLACEHOLDER)
        self.assertEqual(self.problems({}), [f"{new}.bundle: not a JSON Sigstore bundle"])

    # N1: every release any signed index ever listed stays protected

    def test_dropped_then_re_added_release_is_refused(self) -> None:
        self.release()  # v18 lists busybox yurt_1 (B)
        write_package(self.root, "busybox", [("1.37.0", "yurt_0", b"busybox")])
        (self.root / self.B).unlink()
        (self.root / f"{self.B}.bundle").unlink()
        self.commit("drop busybox yurt_1")
        self.release("2026-10-27T00:00:00Z")  # v19 does not list it
        write_package(self.root, "busybox", [("1.37.0", "yurt_0", b"busybox"), ("1.37.0", "yurt_1", b"other bytes")])
        self.commit("re-add busybox yurt_1 with new bytes")
        problems = self.problems({})
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("changed after it was signed", problems[0])
        with self.assertRaisesRegex(rs.SigningError, "refusing to sign"):
            rs.plan(self.root, {}, self.cosign)

    def test_a_dropped_release_re_added_unchanged_needs_its_old_bundle(self) -> None:
        self.release()
        old_bundle = (self.root / f"{self.B}.bundle").read_bytes()
        write_package(self.root, "busybox", [("1.37.0", "yurt_0", b"busybox")])
        (self.root / self.B).unlink()
        (self.root / f"{self.B}.bundle").unlink()
        self.commit("drop busybox yurt_1")
        self.release("2026-10-27T00:00:00Z")
        write_package(self.root, "busybox", [("1.37.0", "yurt_0", b"busybox"), ("1.37.0", "yurt_1", b"busybox 1")])
        self.commit("re-add busybox yurt_1 without its bundle")
        self.assertIn("deleted after", self.problems({})[0])
        with self.assertRaises(rs.SigningError):
            rs.plan(self.root, {}, self.cosign)
        (self.root / f"{self.B}.bundle").write_bytes(old_bundle)
        self.commit("restore its bundle")
        self.assertEqual(self.problems({}), [])

    # N2: a merge that hides the newer signed line is still a rollback

    def test_ours_merge_hiding_newer_signed_indexes_is_a_rollback(self) -> None:
        self.release()  # v18
        git(self.root, "branch", "old")
        self.release("2026-10-27T00:00:00Z")  # v19
        self.release("2026-10-28T00:00:00Z")  # v20
        git(self.root, "checkout", "-q", "old")
        git(self.root, "merge", "-q", "-s", "ours", "-m", "merge main, keep v18", "main")
        git(self.root, "checkout", "-q", "-B", "main")
        self.assertEqual(json.loads((self.root / "index.json").read_bytes())["index_version"], 18)
        self.assertEqual(self.problems({}), ["index.json: index_version 18 rolls back the signed index_version 20"])
        with self.assertRaises(rs.SigningError):
            rs.regenerate_index(self.root, rs.parse_time("2026-10-29T00:00:00Z"), {}, self.cosign)

    # N3: a commit re-holding a signed index beside other package files never wedges

    def test_restored_index_bundle_beside_changed_metadata_does_not_wedge(self) -> None:
        self.release()
        good_bundle = (self.root / "index.json.bundle").read_bytes()
        good_package = (self.root / "packages" / "busybox.json").read_bytes()
        (self.root / "index.json.bundle").unlink()
        self.commit("delete the index bundle")
        (self.root / "index.json.bundle").write_bytes(good_bundle)
        package = json.loads(good_package)
        package["versions"][0]["yanked"] = True
        (self.root / "packages" / "busybox.json").write_bytes(rs.dump_json(package))
        self.commit("restore the bundle, with changed metadata")
        (self.root / "packages" / "busybox.json").write_bytes(good_package)
        self.commit("restore the metadata")
        self.assertEqual(self.problems({}), [])
        self.assertEqual(rs.plan(self.root, {}, self.cosign), [])
        self.release("2026-10-27T00:00:00Z")

    def test_restored_index_bundle_beside_an_added_release_does_not_wedge(self) -> None:
        self.release()
        good_bundle = (self.root / "index.json.bundle").read_bytes()
        (self.root / "index.json.bundle").unlink()
        self.commit("delete the index bundle")
        (self.root / "index.json.bundle").write_bytes(good_bundle)
        new = self.publish("yurt_2", b"busybox 2")  # commits the restored bundle beside a new release
        result = rs.check(self.root, {}, self.cosign)
        self.assertEqual(result.problems, [])
        self.assertEqual(rs.plan(self.root, {}, self.cosign), [new])
        self.release("2026-10-27T00:00:00Z")

    # R3-1: a cosign tool error aborts; only a verification failure drops a candidate

    def test_network_failure_after_the_health_check_drops_no_signed_index(self) -> None:
        # N1's sequence, with TUF unreachable after cosign's first online call.
        self.release()
        write_package(self.root, "busybox", [("1.37.0", "yurt_0", b"busybox")])
        (self.root / self.B).unlink()
        (self.root / f"{self.B}.bundle").unlink()
        self.commit("drop busybox yurt_1")
        self.release("2026-10-27T00:00:00Z")
        write_package(self.root, "busybox", [("1.37.0", "yurt_0", b"busybox"), ("1.37.0", "yurt_1", b"other bytes")])
        self.commit("re-add busybox yurt_1 with new bytes")
        marker = self.root.parent / f"{self.root.name}-network-down"
        os.environ["FAKE_COSIGN_NETWORK_DOWN_AFTER_FIRST"] = str(marker)
        self.addCleanup(os.environ.pop, "FAKE_COSIGN_NETWORK_DOWN_AFTER_FIRST", None)
        self.addCleanup(lambda: marker.unlink(missing_ok=True))
        problems = self.problems({})
        self.assertTrue(marker.exists())  # the network did go down after the first call
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("changed after it was signed", problems[0])

    def test_network_failure_in_the_health_check_aborts(self) -> None:
        self.release()
        os.environ["FAKE_COSIGN_NETWORK_DOWN"] = "1"
        self.addCleanup(os.environ.pop, "FAKE_COSIGN_NETWORK_DOWN", None)
        for name, call in {
            "check": lambda: rs.check(self.root, {}, self.cosign),
            "plan": lambda: rs.plan(self.root, {}, self.cosign),
            "regenerate": lambda: rs.regenerate_index(self.root, rs.parse_time("2026-10-28T00:00:00Z"), {}, self.cosign),
        }.items():
            with self.subTest(name), self.assertRaisesRegex(rs.SigningError, "(?s)cosign health check failed.*trusted root is required"):
                call()

    def test_health_check_without_a_fetched_trusted_root_aborts(self) -> None:
        self.release()
        os.environ["FAKE_COSIGN_NO_TRUSTED_ROOT"] = "1"
        self.addCleanup(os.environ.pop, "FAKE_COSIGN_NO_TRUSTED_ROOT", None)
        with self.assertRaisesRegex(rs.SigningError, "trusted_root.json"):
            rs.check(self.root, {}, self.cosign)

    def test_cosign_crash_on_a_current_bundle_aborts(self) -> None:
        self.release()
        os.environ["FAKE_COSIGN_CRASH_FOR"] = self.sha(self.A)
        self.addCleanup(os.environ.pop, "FAKE_COSIGN_CRASH_FOR", None)
        with self.assertRaisesRegex(rs.SigningError, "cosign could not verify .*panic"):
            rs.check(self.root, {}, self.cosign)

    def test_missing_cosign_aborts(self) -> None:
        self.release()
        with self.assertRaisesRegex(rs.SigningError, "cosign could not run"):
            rs.check(self.root, {}, str(self.root / "no-such-cosign"))

    # P1: a malformed bundle in history is invalid, not a cosign tool error

    def test_malformed_bundle_in_history_is_skipped_not_a_wedge(self) -> None:
        self.release()  # v18
        good_index = (self.root / "index.json").read_bytes()
        good_bundle = (self.root / "index.json.bundle").read_bytes()
        index = json.loads(good_index)
        index["index_version"] = 50
        (self.root / "index.json").write_bytes(rs.dump_json(index))
        malformed = bundle((self.root / "index.json").read_bytes())
        malformed["extra"] = 1  # passes the shape check, cosign rejects it
        (self.root / "index.json.bundle").write_bytes(encode(malformed))
        self.commit("a malformed index bundle")
        self.assertIsNone(rs.bundle_problem(encode(malformed), (self.root / "index.json").read_bytes()))
        problems = self.problems({})
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("index.json.bundle: cosign verify-blob failed: Error: bundle does not contain cert", problems[0])
        (self.root / "index.json").write_bytes(good_index)
        (self.root / "index.json.bundle").write_bytes(good_bundle)
        self.commit("restore the signed index")
        self.assertEqual(self.problems({}), [])
        self.assertEqual(rs.find_anchor(self.root, self.cosign).index_version, 18)
        self.release("2026-10-27T00:00:00Z")

    def test_cosign_that_fails_its_health_check_aborts(self) -> None:
        self.release()
        os.environ["FAKE_COSIGN_BROKEN"] = "1"
        self.addCleanup(os.environ.pop, "FAKE_COSIGN_BROKEN", None)
        for name, call in {
            "check": lambda: rs.check(self.root, {}, self.cosign),
            "plan": lambda: rs.plan(self.root, {}, self.cosign),
            "regenerate": lambda: rs.regenerate_index(self.root, rs.parse_time("2026-10-28T00:00:00Z"), {}, self.cosign),
        }.items():
            with self.subTest(name), self.assertRaisesRegex(rs.SigningError, "cosign health check failed"):
                call()

    def test_cosign_of_another_version_aborts(self) -> None:
        self.release()
        os.environ["FAKE_COSIGN_VERSION"] = "v3.1.4"
        self.addCleanup(os.environ.pop, "FAKE_COSIGN_VERSION", None)
        with self.assertRaisesRegex(rs.SigningError, "cosign v3.0.6 is required"):
            rs.check(self.root, {}, self.cosign)

    # P2: package names

    def test_package_blobs_reads_non_ascii_paths(self) -> None:
        (self.root / "packages" / "p\u00e4ck.json").write_bytes(b"{}\n")
        self.commit("a non-ASCII file name")
        head = git(self.root, "rev-parse", "HEAD").strip()
        self.assertIn("packages/p\u00e4ck.json", rs.package_blobs(self.root, head))

    def test_non_ascii_package_name_is_refused(self) -> None:
        for name in ["p\u00e4ck", "Pkg", "-pkg", "pkg name"]:
            with self.subTest(name):
                write_package(self.root, name, [("1.0.0", "1", b"x")])
                with self.assertRaisesRegex(rs.SigningError, "invalid package name"):
                    rs.check(self.root, self.legacy(), self.cosign)
                (self.root / "packages" / f"{name}.json").unlink()

    # F2: the legacy list is dead once an index is signed

    def test_legacy_entry_re_added_after_the_first_release_is_refused(self) -> None:
        self.release()
        (self.root / f"{self.A}.bundle").write_bytes(rs.PLACEHOLDER)
        self.legacy_path.write_text(f"# header\n{self.A}.bundle {self.sha(self.A)}\n")
        self.commit("re-add a legacy entry")
        problems = self.problems()
        self.assertIn("legacy list must be empty once a signed index.json exists", problems)
        with self.assertRaises(rs.SigningError):
            rs.plan(self.root, self.legacy(), self.cosign)

    def test_deleting_the_index_bundle_does_not_reopen_the_first_run(self) -> None:
        self.release()
        (self.root / "index.json.bundle").write_bytes(rs.PLACEHOLDER)
        self.commit("placeholder index bundle")
        self.assertEqual(self.problems({}), ["index.json.bundle: not a JSON Sigstore bundle"])
        with self.assertRaisesRegex(rs.SigningError, "refusing to regenerate"):
            rs.regenerate_index(self.root, rs.parse_time("2026-10-27T00:00:00Z"), {}, self.cosign)

    # F3: regenerate-index starts from the signed index only

    def test_regenerate_refuses_an_index_edited_after_signing(self) -> None:
        self.release()
        index = json.loads((self.root / "index.json").read_bytes())
        index["index_version"] = 3
        (self.root / "index.json").write_bytes(rs.dump_json(index))
        self.commit("lower the index version")
        with self.assertRaisesRegex(rs.SigningError, "message digest does not match"):
            rs.regenerate_index(self.root, rs.parse_time("2026-10-27T00:00:00Z"), {}, self.cosign)

    def test_restoring_an_older_signed_index_is_a_rollback(self) -> None:
        self.release()
        old_index = (self.root / "index.json").read_bytes()
        old_bundle = (self.root / "index.json.bundle").read_bytes()
        self.release("2026-10-27T00:00:00Z")
        (self.root / "index.json").write_bytes(old_index)
        (self.root / "index.json.bundle").write_bytes(old_bundle)
        self.commit("restore index_version 18")
        self.assertEqual(self.problems({}), ["index.json: index_version 18 rolls back the signed index_version 19"])
        with self.assertRaises(rs.SigningError):
            rs.regenerate_index(self.root, rs.parse_time("2026-10-28T00:00:00Z"), {}, self.cosign)

    def test_regenerate_bumps_above_the_signed_version(self) -> None:
        self.release()
        index = rs.regenerate_index(self.root, rs.parse_time("2026-10-27T12:00:00Z"), {}, self.cosign)
        self.assertEqual(index["index_version"], 19)
        self.assertEqual(index["generated_at"], "2026-10-27T12:00:00Z")
        self.assertEqual(index["expires_at"], "2026-11-03T12:00:00Z")
        self.assertEqual(list(index), ["schema", "index_version", "generated_at", "expires_at", "packages"])
        package = (self.root / "packages" / "zsh.json").read_bytes()
        self.assertEqual(
            index["packages"]["zsh"],
            {"sha256": hashlib.sha256(package).hexdigest(), "size": len(package), "url": rs.metadata_url(hashlib.sha256(package).hexdigest())},
        )

    # metadata copies: an index stays usable whatever main does next (#67)

    def assert_index_resolves(self) -> None:
        for name, entry in json.loads((self.root / "index.json").read_bytes())["packages"].items():
            self.assertEqual(hashlib.sha256((self.root / entry["url"]).read_bytes()).hexdigest(), entry["sha256"], name)
            self.assertEqual(entry["url"], rs.metadata_url(entry["sha256"]))

    def test_the_signed_index_resolves_and_its_copies_stay(self) -> None:
        self.release()
        self.assert_index_resolves()
        old = json.loads((self.root / "index.json").read_bytes())["packages"]["busybox"]["url"]
        self.publish("yurt_2", b"busybox 2")
        self.assert_index_resolves()
        self.assertEqual(self.problems({}), [])
        self.release("2026-10-27T00:00:00Z")
        self.assert_index_resolves()
        good = (self.root / old).read_bytes()
        (self.root / old).unlink()
        self.commit("delete a superseded copy")
        self.assertEqual(self.problems({}), [f"{old}: deleted, but a signed index names it; restore it"])
        (self.root / old).write_bytes(b"{}")
        self.commit("change it")
        self.assertEqual(self.problems({}), [f"{old}: not a metadata file named by its sha256"])
        (self.root / old).write_bytes(good)
        self.commit("restore it")
        self.assertEqual(self.problems({}), [])

    def test_a_symlink_in_place_of_the_copies_is_refused(self) -> None:
        (self.root / "elsewhere").mkdir()
        (self.root / rs.COPIES).symlink_to("../elsewhere")
        with self.assertRaisesRegex(rs.SigningError, "packages/by-hash is a symlink"):
            rs.regenerate_index(self.root, rs.parse_time("2026-10-26T00:00:00Z"), self.legacy(), self.cosign)

    def test_metadata_that_git_cannot_read_is_an_error(self) -> None:
        self.release()
        copy = json.loads((self.root / "index.json").read_bytes())["packages"]["zsh"]["url"]
        for lost, failed in [(copy, "cat-file"), ("packages", "ls-tree")]:
            blob = rs.git(self.root, "rev-parse", f"HEAD:{lost}").decode().strip()
            (self.root / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
            with self.subTest(lost), self.assertRaisesRegex(rs.SigningError, f"git {failed} failed"):
                self.problems({})

    def test_a_signed_commit_that_git_cannot_read_is_an_error(self) -> None:
        for rel in [self.A, self.B, self.C, "index.json"]:  # an index of the old form: HEAD keeps no copy of its metadata
            self.sign(rel)
        rs.prune_legacy(self.root, self.legacy_path)
        self.commit("release of the old form")
        signed = rs.git(self.root, "rev-parse", "HEAD").decode().strip()
        self.publish("yurt_2", b"busybox 2")
        self.release("2026-10-27T00:00:00Z")
        check = lambda: self.problems({})
        plan = lambda: rs.plan(self.root, {}, self.cosign)
        regenerate = lambda: rs.regenerate_index(self.root, rs.parse_time("2026-10-28T00:00:00Z"), {}, self.cosign)
        lost = {"": "rev-list", "^{tree}": "rev-list", ":packages": "ls-tree"}
        lost |= dict.fromkeys([":packages/busybox.json", ":index.json", ":index.json.bundle"], "cat-file")
        for name, failed in lost.items():
            blob = rs.git(self.root, "rev-parse", f"{signed}{name}").decode().strip()
            path = self.root / ".git" / "objects" / blob[:2] / blob[2:]
            path.rename(self.root / "lost")
            for run in (check, plan, regenerate) if name == ":index.json.bundle" else (check,):
                with self.subTest(name), self.assertRaisesRegex(rs.SigningError, f"git {failed} failed"):
                    run()
            (self.root / "lost").rename(path)
        self.assertEqual(check(), [])
        git(self.root, "update-ref", "-d", "HEAD")
        self.assertRaisesRegex(rs.SigningError, "HEAD names no commit", check)

    def test_signatures_that_git_log_shows_are_not_read_as_commits(self) -> None:
        gpg = self.root / ".git" / "gpg"  # signs anything; git log shows its stderr
        gpg.write_text("#!/bin/sh\ncat >/dev/null\nprintf '\\n[GNUPG:] SIG_CREATED \\n' >&2\necho '-----BEGIN PGP SIGNATURE-----'\n")
        gpg.chmod(0o755)
        for setting in [f"gpg.program={gpg}", "gpg.format=openpgp", "commit.gpgSign=true", "log.showSignature=true"]:
            git(self.root, "config", *setting.split("="))
        self.release()
        self.assertIn(b"SIG_CREATED", rs.git(self.root, "log", "--format=%H"))
        self.assertEqual(self.problems({}), [])

    def test_the_committed_metadata_is_checked_not_the_checkout(self) -> None:
        crlf = rs.metadata_url(hashlib.sha256(b"{}\r\n").hexdigest())
        (self.root / rs.COPIES).mkdir()
        (self.root / crlf).write_bytes(b"{}\r\n")
        (self.root / ".gitattributes").write_text("*.json text\n")  # commits LF, and leaves the file as it is
        (self.root / "packages" / "zsh.json").chmod(0o755)
        self.commit("a re-encoded copy and an executable source")
        self.assertEqual(
            self.problems(),
            [f"{crlf}: not a metadata file named by its sha256", "packages/zsh.json: not a regular file (mode 100755)"],
        )

    def test_the_first_release_after_a_signed_index_of_the_old_form(self) -> None:
        """main when this lands: the signed index names packages/<name>.json, and a publish may come first."""
        index = json.loads((self.root / "index.json").read_bytes())  # setUp's, of the old form
        for rel in [self.A, self.B, self.C, "index.json"]:
            self.sign(rel)
        rs.prune_legacy(self.root, self.legacy_path)
        self.commit("release of the old form")
        self.assertEqual(index["packages"]["zsh"]["url"], "packages/zsh.json")
        self.assertEqual(self.problems({}), [])
        new = self.publish("yurt_2", b"busybox 2")
        self.assertEqual(self.problems({}), [])
        self.assertEqual(rs.plan(self.root, {}, self.cosign), [new])
        self.release()
        self.assert_index_resolves()

    def test_a_copy_with_a_wrong_name_is_refused_and_can_be_removed(self) -> None:
        self.release()
        wrong = self.root / rs.metadata_url("0" * 64)
        wrong.write_bytes(b"{}")
        self.commit("a pull request adds a copy")
        self.assertEqual(self.problems({}), [f"{rs.metadata_url('0' * 64)}: not a metadata file named by its sha256"])
        wrong.unlink()
        self.commit("remove it")
        self.release("2026-10-27T00:00:00Z")

    def test_a_removed_package_leaves_the_index_and_keeps_its_copies(self) -> None:
        self.release()
        shutil.rmtree(self.root / "artifacts" / "zsh")
        (self.root / "packages" / "zsh.json").unlink()
        self.commit("remove zsh")
        self.assert_index_resolves()
        self.release("2026-10-27T00:00:00Z")
        self.assertEqual(list(json.loads((self.root / "index.json").read_bytes())["packages"]), ["busybox"])

    def test_regenerate_refuses_time_that_does_not_advance(self) -> None:
        for now in ["2026-09-22T06:12:06Z", "2026-09-01T00:00:00Z"]:
            with self.subTest(now), self.assertRaises(rs.SigningError):
                rs.regenerate_index(self.root, rs.parse_time(now), self.legacy(), self.cosign)

    def test_regenerate_refuses_a_record_that_does_not_match_its_archive(self) -> None:
        (self.root / self.B).write_bytes(b"replaced")
        with self.assertRaisesRegex(rs.SigningError, "does not match its package record"):
            rs.regenerate_index(self.root, rs.parse_time("2026-10-25T00:00:00Z"), self.legacy(), self.cosign)

    # cosign: identity bound, and a forged anchor does not count

    def test_cosign_rejects_a_bundle_from_another_identity(self) -> None:
        self.release()
        other = (SUBJECT.replace("refs/heads/main", "refs/heads/dev"), ISSUER)
        self.sign(self.A, signer=other)  # right certificate shape, wrong signer
        self.assertIsNone(rs.bundle_problem((self.root / f"{self.A}.bundle").read_bytes(), (self.root / self.A).read_bytes()))
        problems = self.problems({})
        self.assertEqual(len(problems), 1)
        self.assertIn("cosign verify-blob failed: Error: failed to verify signature: identity mismatch", problems[0])

    def test_a_forged_index_bundle_in_history_is_not_an_anchor(self) -> None:
        index = json.loads((self.root / "index.json").read_bytes())
        index["index_version"] = 1000
        (self.root / "index.json").write_bytes(rs.dump_json(index))
        self.sign("index.json", signer=("https://example.com/forger", ISSUER))
        self.commit("forged index")
        self.assertIsNotNone(rs.find_anchor(self.root))  # the shape alone accepts it
        self.assertIsNone(rs.find_anchor(self.root, self.cosign))

    def test_shallow_clone_is_refused(self) -> None:
        self.release()
        clone = self.root.parent / f"{self.root.name}-shallow"
        subprocess.run(["git", "clone", "-q", "--depth", "1", f"file://{self.root}", str(clone)], check=True)
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(clone)]))
        with self.assertRaisesRegex(rs.SigningError, "shallow clone"):
            rs.check(clone, {}, self.cosign)

    # other shape rules

    def test_stray_bundles_and_unknown_legacy_entries(self) -> None:
        (self.root / "artifacts" / "orphan.yurtpkg.bundle").write_bytes(rs.PLACEHOLDER)
        legacy = {**self.legacy(), "artifacts/gone.yurtpkg.bundle": "0" * 64}
        self.assertEqual(
            self.problems(legacy),
            [
                "artifacts/orphan.yurtpkg.bundle: no index.json or published archive to sign",
                "legacy entry artifacts/gone.yurtpkg.bundle: not a bundle path this repository expects",
            ],
        )

    def test_a_symlinked_bundle_is_rejected(self) -> None:
        self.release()
        (self.root / f"{self.A}.bundle").unlink()
        (self.root / f"{self.A}.bundle").symlink_to(self.root / "index.json.bundle")
        self.assertEqual(self.problems({}), [f"{self.A}.bundle: is a symlink"])

    def test_published_archives_refuses_bad_records(self) -> None:
        package = self.root / "packages" / "zsh.json"
        record = json.loads(package.read_bytes())
        for name, change in {
            "escape": {"url": "artifacts/../index.json"},
            "outside artifacts": {"url": "index.json"},
            "other signer": {"signing": {"subject": SUBJECT.replace("release", "publish-package"), "issuer": ISSUER}},
            "missing archive": {"url": "artifacts/zsh/5.9.0/zsh-5.9.0-yurt_9.yurtpkg"},
        }.items():
            with self.subTest(name):
                bad = {**record, "versions": [{**record["versions"][0], **change}]}
                package.write_bytes(rs.dump_json(bad))
                with self.assertRaises(rs.SigningError):
                    rs.published_archives(self.root)

    def test_legacy_file_format(self) -> None:
        self.legacy_path.write_text(f"{self.A}.bundle\n")
        with self.assertRaisesRegex(rs.SigningError, "expected '<bundle path> <archive sha256>'"):
            self.legacy()

    def test_prune_keeps_the_header_and_drops_signed_entries(self) -> None:
        self.sign(self.A)
        self.assertEqual(
            rs.prune_legacy(self.root, self.legacy_path),
            [f"{self.B}.bundle {self.sha(self.B)}", f"{self.C}.bundle {self.sha(self.C)}"],
        )
        self.assertEqual(
            self.legacy_path.read_text(),
            f"# header\n{self.B}.bundle {self.sha(self.B)}\n{self.C}.bundle {self.sha(self.C)}\n",
        )

    # the CLI, end to end as release.yml drives it, with the identity-checking fake cosign

    def test_release_sequence_through_the_cli(self) -> None:
        legacy = str(self.legacy_path)

        def run(*args: str, code: int = 0) -> str:
            result = subprocess.run(
                [sys.executable, str(TOOL), "--repo-root", str(self.root), *args],
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, code, result.stdout + result.stderr)
            return result.stdout + result.stderr

        self.assertIn("ok: 0 valid bundles, 4 legacy placeholders, 0 pending archives", run("check", "--legacy", legacy, "--cosign", self.cosign))
        self.assertIn("4 legacy and 0 pending bundles are unsigned", run("check", "--strict", "--legacy", legacy, code=1))
        to_sign = run("plan", "--legacy", legacy, "--cosign", self.cosign).split()
        self.assertEqual(to_sign, [self.A, self.B, self.C])
        run("regenerate-index", "--legacy", legacy, "--cosign", self.cosign, "--now", "2026-10-25T00:00:00Z")
        for rel in to_sign + ["index.json"]:
            subprocess.run([self.cosign, "sign-blob", "--yes", "--bundle", str(self.root / f"{rel}.bundle"), str(self.root / rel)], check=True)
        self.assertIn("no signature named by the hash of index.json", run("check", "--strict", "--cosign", self.cosign, code=1))
        named = self.name_index_bundle()
        self.assertIn("ok: 4 valid bundles, 0 legacy placeholders, 0 pending archives", run("check", "--strict", "--cosign", self.cosign))
        index = (self.root / "index.json").read_bytes()
        named.unlink()  # index.json changes below
        copy = self.root / json.loads(index)["packages"]["zsh"]["url"]
        copy.rename(self.root / "moved")
        self.assertIn("names no metadata copy for zsh", run("check", "--strict", "--cosign", self.cosign, code=1))
        (self.root / "moved").rename(copy)
        (self.root / "index.json").write_bytes(index.replace(copy.relative_to(self.root).as_posix().encode(), b"packages/zsh.json"))
        self.sign("index.json")
        self.assertIn("names no metadata copy for zsh", run("check", "--strict", "--cosign", self.cosign, code=1))
        (self.root / "index.json").write_bytes(index)
        self.sign("index.json")
        run("prune-legacy", "--legacy", legacy)
        self.assertEqual(self.legacy_path.read_text(), "# header\n")
        self.commit("release")
        self.assertIn("ok: 4 valid bundles", run("check", "--legacy", legacy, "--cosign", self.cosign))
        # A bundle signed by another identity passes the shape check but not cosign.
        subprocess.run(
            [self.cosign, "sign-blob", "--yes", "--bundle", str(self.root / f"{self.A}.bundle"), str(self.root / self.A)],
            check=True,
            env={**os.environ, "FAKE_COSIGN_SUBJECT": "https://example.com/other"},
        )
        self.assertIn("ok: 4 valid bundles", run("check"))
        self.assertIn("identity mismatch", run("check", "--cosign", self.cosign, code=1))


class CommittedRepositoryTest(unittest.TestCase):
    """The CI guard on the repository as committed (CI also runs it with cosign)."""

    def test_committed_bundles_pass_the_check(self) -> None:
        result = rs.check(ROOT, rs.read_legacy(LEGACY))
        self.assertEqual(result.problems, [])
        self.assertGreater(result.valid + result.legacy + result.pending, 0)

    def test_legacy_list_only_pins_archives_that_existed_before_release_yml(self) -> None:
        allowed = {
            "artifacts/busybox/1.37.0/busybox-1.37.0-yurt_0.yurtpkg.bundle": "41cfd7e93bdcfc3b05f8af4d319f2eac2c253d3b7d49765163dd71945674b2dd",
            "artifacts/clang/23.0.0/clang-23.0.0-yurt_0.yurtpkg.bundle": "0b41781e6bd9ed229872cfee2270c8c599603a86eeec466fefc381446825dc4f",
            "artifacts/libcxx/22.1.0/libcxx-22.1.0-1.yurtpkg.bundle": "b42d1d58e20c3f425e88699e8d1e549f1afe74477b72873c053789180b167df9",
            "artifacts/ncurses/6.5.0/ncurses-6.5.0-yurt_0.yurtpkg.bundle": "533a73fc3cbadde2107d0d7f62d984e14885c33ac232867e9b956ea3aeda1026",
            "artifacts/openssl/4.0.0/openssl-4.0.0-1.yurtpkg.bundle": "0a36496180d78739bff7dedf4efce526063a620fbdaed06ab4a2ef5f3b1c9894",
            "artifacts/pkg/0.1.0/pkg-0.1.0-yurt_0.yurtpkg.bundle": "5b02418555dc098fd44ecc7af56a8f97d637636ec23590ce5129f1c26fccff7b",
            "artifacts/pkg/0.1.1/pkg-0.1.1-1.yurtpkg.bundle": "b9138e31040c635d09fc81d0c6a54d92a26fdb88d94669c8289d1068f514bf1d",
            "artifacts/pkg/0.1.1/pkg-0.1.1-2.yurtpkg.bundle": "625b0e0c07ea5139def5da239d3d8219485f7f8db34031ca839b66f596bfcc6f",
            "artifacts/yurt-greet/0.1.0/yurt-greet-0.1.0-yurt_0.yurtpkg.bundle": "c8845ff2fceef34bde0d261653719995c700477cbf602f903d80e1ed879dd7a2",
            "artifacts/zlib/1.3.1/zlib-1.3.1-1.yurtpkg.bundle": "a26bb9aa98fc6e09b4dc280a2f32882b0d8aa4e695b823c60addf01028cbdf40",
            "artifacts/zsh/5.9.0/zsh-5.9.0-yurt_0.yurtpkg.bundle": "6923f054c8fe35a0bbcbe15f26fa8179b10d83e5d1a985180804c01b2c67560d",
            "artifacts/zsh/5.9.0/zsh-5.9.0-yurt_1.yurtpkg.bundle": "61674b3f4a9a933d20030396b428fe1201ff3236e4de933e524d725acce2d578",
        }
        self.assertLessEqual(rs.read_legacy(LEGACY).items(), allowed.items())


def fake_cosign_main(argv: list[str]) -> int:
    """sign-blob signs as FAKE_COSIGN_SUBJECT (default: the pinned subject); verify-blob
    accepts only a bundle whose signature binds the payload to the identity it is asked for."""
    command = argv[0]
    if command == "version":
        print(f"GitVersion:    {os.environ.get('FAKE_COSIGN_VERSION', 'v3.0.6')}")
        return 0
    bundle_path = Path(argv[argv.index("--bundle") + 1])
    payload = Path(argv[-1]).read_bytes()
    if command == "sign-blob":
        signer = (os.environ.get("FAKE_COSIGN_SUBJECT", SUBJECT), ISSUER)
        bundle_path.write_bytes(encode(bundle(payload, signer=signer)))
        return 0
    if command == "verify-blob":
        if hashlib.sha256(payload).hexdigest() in os.environ.get("FAKE_COSIGN_CRASH_FOR", "").split():
            print("panic: runtime error: invalid memory address or nil pointer dereference", file=sys.stderr)
            return 2
        if "--trusted-root" in argv:  # offline: verifies against this file only
            if not Path(argv[argv.index("--trusted-root") + 1]).is_file():
                print("Error: reading trusted root: no such file or directory", file=sys.stderr)
                return 1
        else:  # online: cosign refreshes its TUF repository first
            marker = os.environ.get("FAKE_COSIGN_NETWORK_DOWN_AFTER_FIRST")
            if os.environ.get("FAKE_COSIGN_NETWORK_DOWN") or (marker and Path(marker).exists()):
                # What cosign v3.0.6 prints when TUF is unreachable.
                print(
                    "WARNING: Could not fetch trusted_root.json from the TUF repository. Continuing with individual targets.\n"
                    "Error: trusted root is required when using new bundle format",
                    file=sys.stderr,
                )
                return 1
            if marker:
                Path(marker).write_text("down from now on\n")
            tuf_root = os.environ.get("TUF_ROOT")
            if tuf_root and not os.environ.get("FAKE_COSIGN_NO_TRUSTED_ROOT"):
                target = Path(tuf_root, "tuf-repo-cdn.sigstore.dev", "targets", "trusted_root.json")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text('{"fake": "trusted root"}\n')
        subject = argv[argv.index("--certificate-identity") + 1]
        issuer = argv[argv.index("--certificate-oidc-issuer") + 1]
        if os.environ.get("FAKE_COSIGN_BROKEN"):  # e.g. a stale trusted root: everything fails
            print("Error: failed to verify certificate: unable to verify certificate chain", file=sys.stderr)
            return 1
        if payload == RealBundleTest.payload and bundle_path.read_bytes() == RealBundleTest.bundle:
            return 0 if (subject, issuer) == (GORELEASER_SUBJECT, ISSUER) else 1
        try:
            data = json.loads(bundle_path.read_bytes())
        except ValueError:
            data = None
        if isinstance(data, dict) and set(data) - {"mediaType", "verificationMaterial", "messageSignature"}:
            # What cosign v3.0.6 prints for a bundle with an unknown top-level field.
            print("Error: bundle does not contain cert for verification, please provide public key", file=sys.stderr)
            return 1
        try:
            signature = json.loads(bundle_path.read_bytes())["messageSignature"]["signature"]
        except (ValueError, KeyError, TypeError):
            print("Error: bundle does not parse", file=sys.stderr)
            return 1
        if signature != fake_signature(payload, subject, issuer):
            # cosign v3.0.6 reports every verification failure as "Error: failed to verify ..."
            print("Error: failed to verify signature: identity mismatch or bad signature", file=sys.stderr)
            return 1
        return 0
    return 2


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--fake-cosign":
        sys.exit(fake_cosign_main(sys.argv[2:]))
    unittest.main()
