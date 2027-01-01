#!/usr/bin/env python3
"""Index regeneration and Sigstore bundle checks for the package repository.

`release.yml` uses this script to regenerate `index.json`, to list the archives
that still need a signature, and to check every committed bundle before it
pushes. CI runs the same check on every pull request and push.

Clients (`pkg` from YurtOS/yurt-pkg) verify a bundle as a Sigstore bundle
v0.3 (`application/vnd.dev.sigstore.bundle.v0.3+json`) with a message
signature over the raw payload bytes, not a DSSE envelope. The leaf
certificate must carry exactly the subject and issuer below, which images pin
in `/etc/yurt-pkg/trusted-repos.toml`. `check` tests that shape, the payload
digest and the certificate identity. With `--cosign` it also runs a full
`cosign verify-blob` (certificate chain, signature, transparency log) on each
bundle.

What may be signed is anchored in git history (a full clone is required):
every commit on any line of history that holds a validly signed index.json.
The current index must not have a lower index_version than any of them.
Every release (name, version, build) that any of them ever listed was signed;
its record must not change, its url must not move to another release, and its
bundle must stay valid. Only releases no signed index ever listed may be
unsigned ("pending") and get signed, and only if a Publish Package run on main
produced them: the one commit that added the archive is that workflow's own
(see provenance_problem). Before any index was signed (the first run),
the legacy list names the 12 archives committed with placeholder bundles,
each pinned to its sha256; once an anchor exists the list must be empty.

Subcommands (all take --legacy FILE and --cosign BIN):

  regenerate-index --now <RFC 3339>   check the tree, verify the current
                                      index.json against its bundle, then
                                      rebuild it from packages/*.json with
                                      index_version above the anchor's,
                                      generated_at now, expires_at + 7 days
  plan                                print the archives that may be signed now
                                      (pending or legacy), one path per line;
                                      fail if the check finds any problem
  check [--strict]                    fail on any problem; --strict also fails
                                      on any unsigned (legacy or pending) path,
                                      and without the current index's signature
                                      in index-bundles/
  prune-legacy                        drop the entries of FILE that now hold a
                                      valid bundle
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

SUBJECT = "https://github.com/YurtOS/yurt-packages/.github/workflows/release.yml@refs/heads/main"
ISSUER = "https://token.actions.githubusercontent.com"
MEDIA_TYPE = "application/vnd.dev.sigstore.bundle.v0.3+json"
PLACEHOLDER = b"local test fixture bundle\n"
# Rekor v1 hashedrekord entries, as cosign v3.0.6 writes them on public-good.
# A change of log format (Rekor v2 writes hashedrekord 0.0.2) must first be
# proven against yurt-pkg's verifier.
TLOG_KIND = ("hashedrekord", "0.0.1")
INDEX = "index.json"
COPIES = "packages/by-hash"
INDEX_BUNDLES = "index-bundles"
VALID_NAME = re.compile(r"[a-z0-9][a-z0-9._+-]*")
EXPIRY = dt.timedelta(days=7)
# Fulcio certificate extensions: the OIDC issuer (v2 is a DER UTF8String, v1
# the raw string).
OID_ISSUER_V2 = "1.3.6.1.4.1.57264.1.8"
OID_ISSUER_V1 = "1.3.6.1.4.1.57264.1.1"


# Publish Package's commit (publish-package.yml, "Commit repository update"):
# this committer, this message, one parent. Only that workflow's push reaches
# main with such a commit: main's ruleset lets only the writer app push
# without a pull request, and a pull request lands as a squash commit whose
# committer is GitHub.
PUBLISHER = "github-actions[bot] <41898282+github-actions[bot]@users.noreply.github.com>"
PUBLISH_MESSAGE = re.compile(r"chore: publish (\S+(?:, \S+)*)\n?")


class SigningError(Exception):
    pass


def format_time(value: dt.datetime) -> str:
    return value.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_time(value: str) -> dt.datetime:
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise SigningError(f"invalid RFC 3339 time {value!r}") from error
    if parsed.tzinfo is None:
        raise SigningError(f"time {value!r} has no UTC offset")
    return parsed.astimezone(dt.timezone.utc)


def dump_json(value: object) -> bytes:
    """The bytes serde_json::to_vec_pretty writes, plus a newline."""
    return (json.dumps(value, indent=2, ensure_ascii=False) + "\n").encode()


@dataclass(frozen=True)
class Archive:
    package: str
    version: str
    build: str
    path: str  # relative to the repository root
    sha256: str
    size: int

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.package, self.version, self.build)


def published_archives(root: Path) -> list[Archive]:
    """Every archive that packages/*.json lists, checked against its file."""
    archives = []
    for package_path in sorted((root / "packages").glob("*.json")):
        package = json.loads(package_path.read_bytes())
        if not VALID_NAME.fullmatch(package_path.stem):
            raise SigningError(f"invalid package name {package_path.stem!r}: expected {VALID_NAME.pattern}")
        if package.get("name") != package_path.stem:
            raise SigningError(f"{package_path.relative_to(root)} declares name {package.get('name')!r}")
        for version in package["versions"]:
            url = version["url"]
            parts = Path(url).parts
            if not url.startswith("artifacts/") or ".." in parts or not url.endswith(".yurtpkg"):
                raise SigningError(f"{package_path.name}: archive url {url!r} is not under artifacts/")
            if version["signing"] != {"subject": SUBJECT, "issuer": ISSUER}:
                raise SigningError(f"{url}: package record names signer {version['signing']}, not {SUBJECT}")
            file = root / url
            if not file.is_file() or file.is_symlink():
                raise SigningError(f"{url}: archive is missing")
            data = file.read_bytes()
            if len(data) != version["size"] or hashlib.sha256(data).hexdigest() != version["sha256"]:
                raise SigningError(f"{url}: archive does not match its package record")
            archives.append(
                Archive(package_path.stem, version["version"], version["build"], url, version["sha256"], version["size"])
            )
    return archives


def metadata_url(sha256: str) -> str:
    """A copy of a package's metadata, for the index: a publish or a yank changes packages/<name>.json, never a copy."""
    return f"{COPIES}/{sha256}.json"


def index_bundle_url(index: bytes) -> str:
    """Where the signature of `index` is kept under the index's hash."""
    return f"{INDEX_BUNDLES}/{hashlib.sha256(index).hexdigest()}.bundle"


def unresolved(root: Path, index: dict) -> list[str]:
    """The packages whose index entry does not point at its copy (`check` checks what the copies hold)."""
    entries = index["packages"].items()
    return [name for name, e in entries if e["url"] != metadata_url(e["sha256"]) or not (root / e["url"]).is_file()]


def regenerate_index(root: Path, now: dt.datetime, legacy: dict[str, str] | None = None, cosign: str | None = None) -> dict:
    """Rebuild index.json; refuses unless the tree checks clean and the
    current index.json is the signed one (or, before any index was signed,
    carries the placeholder bundle)."""
    legacy = legacy or {}
    result = check(root, legacy, cosign)
    if result.problems:
        raise SigningError("refusing to regenerate the index: " + "; ".join(result.problems))
    index_path = root / INDEX
    previous = json.loads(index_path.read_bytes())
    if previous.get("schema") != 1:
        raise SigningError(f"unsupported index schema {previous.get('schema')!r}")
    if result.anchor is None:
        if (root / f"{INDEX}.bundle").read_bytes() != PLACEHOLDER:
            raise SigningError("no signed index in history, and index.json.bundle is not the legacy placeholder")
    elif not result.index_signed:
        raise SigningError("index.json is not the signed index")
    floor = max(previous["index_version"], result.anchor.index_version if result.anchor else 0)
    if now <= parse_time(previous["generated_at"]):
        raise SigningError(f"--now {format_time(now)} is not after generated_at {previous['generated_at']}")
    if (root / COPIES).is_symlink():
        raise SigningError(f"{COPIES} is a symlink")
    (root / COPIES).mkdir(exist_ok=True)
    packages = {}
    for package_path in sorted((root / "packages").glob("*.json")):
        data = package_path.read_bytes()
        sha256 = hashlib.sha256(data).hexdigest()
        url = metadata_url(sha256)
        (root / url).write_bytes(data)
        packages[package_path.stem] = {"sha256": sha256, "size": len(data), "url": url}
    index = {
        "schema": 1,
        "index_version": floor + 1,
        "generated_at": format_time(now),
        "expires_at": format_time(now + EXPIRY),
        "packages": dict(sorted(packages.items())),
    }
    index_path.write_bytes(dump_json(index))
    return index


def _der_utf8(value: bytes) -> str:
    """Decode a DER UTF8String with a short or long length."""
    if len(value) < 2 or value[0] != 0x0C:
        raise SigningError("issuer extension is not a UTF8String")
    length = value[1]
    offset = 2
    if length & 0x80:
        count = length & 0x7F
        length = int.from_bytes(value[2 : 2 + count], "big")
        offset = 2 + count
    if offset + length != len(value):
        raise SigningError("issuer extension has a bad length")
    return value[offset:].decode()


def certificate_identity(raw: bytes) -> tuple[list[str], str]:
    from cryptography import x509

    cert = x509.load_der_x509_certificate(raw)
    try:
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
    except x509.ExtensionNotFound as error:
        raise SigningError("certificate has no subject alternative name") from error
    subjects = san.get_values_for_type(x509.UniformResourceIdentifier)
    for oid, decode in ((OID_ISSUER_V2, _der_utf8), (OID_ISSUER_V1, lambda value: value.decode())):
        try:
            ext = cert.extensions.get_extension_for_oid(x509.ObjectIdentifier(oid))
        except x509.ExtensionNotFound:
            continue
        return subjects, decode(ext.value.value)
    raise SigningError("certificate has no Fulcio OIDC issuer extension")


def bundle_problem(bundle: bytes, payload: bytes) -> str | None:
    """Why `bundle` is not a release.yml bundle for `payload`, or None."""
    try:
        data = json.loads(bundle)
    except (ValueError, UnicodeDecodeError):
        return "not a JSON Sigstore bundle"
    if not isinstance(data, dict):
        return "not a JSON Sigstore bundle"
    try:
        return _bundle_problem(data, payload)
    except (AttributeError, TypeError, KeyError):
        return "malformed Sigstore bundle"


def _bundle_problem(data: dict, payload: bytes) -> str | None:
    if data.get("mediaType") != MEDIA_TYPE:
        return f"media type is {data.get('mediaType')!r}, expected {MEDIA_TYPE}"
    if "dsseEnvelope" in data or "messageSignature" not in data:
        return "expected a message signature over the raw payload, not a DSSE envelope"
    signature = data["messageSignature"]
    digest = signature.get("messageDigest", {})
    if digest.get("algorithm") != "SHA2_256":
        return f"digest algorithm is {digest.get('algorithm')!r}, expected SHA2_256"
    try:
        signed = base64.b64decode(digest.get("digest", ""), validate=True)
    except ValueError:
        return "message digest is not base64"
    if signed != hashlib.sha256(payload).digest():
        return "message digest does not match the payload"
    if not signature.get("signature"):
        return "message signature is empty"
    material = data.get("verificationMaterial", {})
    entries = material.get("tlogEntries") or []
    if not entries or not all(entry.get("inclusionProof") and entry.get("integratedTime") for entry in entries):
        return "no transparency log entry with an inclusion proof"
    kinds = {(entry.get("kindVersion", {}).get("kind"), entry.get("kindVersion", {}).get("version")) for entry in entries}
    if kinds != {TLOG_KIND}:
        return f"log entry kinds {sorted(kinds)}, expected {TLOG_KIND} (the format yurt-pkg's verifier is proven on)"
    raw = material.get("certificate", {}).get("rawBytes")
    if not raw:
        return "no leaf certificate (keyless signing carries one)"
    try:
        subjects, issuer = certificate_identity(base64.b64decode(raw, validate=True))
    except (SigningError, ValueError) as error:
        return f"unreadable certificate: {error}"
    if subjects != [SUBJECT]:
        return f"certificate subject is {subjects}, expected {SUBJECT}"
    if issuer != ISSUER:
        return f"certificate issuer is {issuer!r}, expected {ISSUER}"
    return None


COSIGN_VERSION = "v3.0.6"
# A real GitHub Actions bundle and its identity (see tests/fixtures/sigstore/README.md).
HEALTH_FIXTURE = Path(__file__).resolve().parent.parent / "tests" / "fixtures" / "sigstore"
HEALTH_SUBJECT = "https://github.com/goreleaser/goreleaser/.github/workflows/release.yml@refs/tags/v2.19.0"


def _run_cosign(cosign: str, args: list[str], tuf_root: Path) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            [cosign, *args],
            capture_output=True,
            text=True,
            timeout=300,
            env={**os.environ, "TUF_ROOT": str(tuf_root)},
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SigningError(f"cosign could not run: {error}") from error


class Cosign:
    """One run's cosign: health-checked once, then strictly offline.

    The health check fetches the public-good trusted root over TUF into a
    fresh per-run TUF_ROOT. Every verify-blob after that, the health check's
    own second verify included, uses `--trusted-root` with that file and
    never touches the network. So after the health check, an exit 1 can only
    be about the bundle (cosign's CLI exits 1 for every error), and a network
    failure can only abort the health check."""

    def __init__(self, binary: str) -> None:
        self.binary = binary
        self._tmp = tempfile.TemporaryDirectory(prefix="cosign-tuf-")
        self.tuf_root = Path(self._tmp.name)
        self.trusted_root = self.tuf_root / "tuf-repo-cdn.sigstore.dev" / "targets" / "trusted_root.json"
        self._health_check()

    def run(self, args: list[str]) -> subprocess.CompletedProcess:
        return _run_cosign(self.binary, args, self.tuf_root)

    def verify_blob(self, bundle: Path, payload: Path, subject: str, offline: bool = True) -> tuple[int, str]:
        args = ["verify-blob"]
        if offline:
            args += ["--new-bundle-format", "--trusted-root", str(self.trusted_root)]
        args += ["--bundle", str(bundle), "--certificate-identity", subject, "--certificate-oidc-issuer", ISSUER, str(payload)]
        result = self.run(args)
        return result.returncode, (result.stderr or result.stdout).strip()

    def _health_check(self) -> None:
        version = self.run(["version"])
        versions = [line.split()[-1] for line in version.stdout.splitlines() if line.startswith("GitVersion:")]
        if version.returncode != 0 or versions != [COSIGN_VERSION]:
            raise SigningError(f"cosign {COSIGN_VERSION} is required, got {versions or version.stdout.strip()!r}")
        fixture = (
            HEALTH_FIXTURE / "goreleaser-v2.19.0-checksums.txt.sigstore.json",
            HEALTH_FIXTURE / "goreleaser-v2.19.0-checksums.txt",
        )
        code, output = self.verify_blob(*fixture, HEALTH_SUBJECT, offline=False)  # fetches the trusted root
        if code != 0:
            raise SigningError(f"cosign health check failed (it does not verify the goreleaser fixture, exit {code}): {output}")
        if not self.trusted_root.is_file():
            raise SigningError(f"cosign health check failed: it fetched no {self.trusted_root}")
        code, output = self.verify_blob(*fixture, HEALTH_SUBJECT)
        if code != 0:
            raise SigningError(f"cosign health check failed against the fetched trusted_root.json (exit {code}): {output}")


def open_cosign(cosign: "str | Cosign | None") -> "Cosign | None":
    return Cosign(cosign) if isinstance(cosign, str) else cosign


def cosign_problem(cosign: Cosign, bundle: Path, payload: Path) -> str | None:
    """None if it verifies, the failure if cosign rejects it (exit 1, after the
    health check). Any other exit, a missing binary or a timeout raises."""
    code, output = cosign.verify_blob(bundle, payload, SUBJECT)
    if code == 0:
        return None
    if code == 1:
        return f"cosign verify-blob failed: {output}"
    raise SigningError(f"cosign could not verify {bundle.name} (exit {code}): {output}")


def cosign_bytes_problem(cosign: Cosign, bundle: bytes, payload: bytes) -> str | None:
    with tempfile.TemporaryDirectory() as tmp:
        bundle_path = Path(tmp, "payload.bundle")
        payload_path = Path(tmp, "payload")
        bundle_path.write_bytes(bundle)
        payload_path.write_bytes(payload)
        return cosign_problem(cosign, bundle_path, payload_path)


def verify(bundle: bytes, payload: bytes, cosign: Cosign | None) -> str | None:
    problem = bundle_problem(bundle, payload)
    if problem is None and cosign:
        problem = cosign_bytes_problem(cosign, bundle, payload)
    return problem


def git(root: Path, *args: str) -> bytes | None:
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True)
    return result.stdout if result.returncode == 0 else None


def read_git(root: Path, *args: str) -> bytes:
    data = git(root, *args)
    if data is None:
        raise SigningError(f"git {args[0]} failed")
    return data


@dataclass
class Anchor:
    """Everything any signed index in history ever covered.

    A candidate is every commit, on any line of history (--full-history, so a
    merge cannot hide one), that holds an index.json and an index.json.bundle
    that verify (with --cosign, by cosign verify-blob too).
    """

    index_version: int  # the highest signed index_version
    index: bytes  # the signed index.json with that version
    releases: dict[tuple[str, str, str], set[tuple[str, str, int]]]  # key -> signed (url, sha256, size)
    urls: dict[str, tuple[str, str, str]]  # signed archive url -> key
    copies: set[str]  # every metadata copy a signed index named
    index_bundles: dict[str, set[bytes]]  # index_bundle_url of a signed index -> its signatures


def find_anchor(root: Path, cosign: "str | Cosign | None" = None) -> Anchor | None:
    if git(root, "rev-parse", "--is-inside-work-tree") is None:
        raise SigningError("not a git checkout: the signed history is needed")
    if git(root, "rev-parse", "--is-shallow-repository") != b"false\n":
        raise SigningError("shallow clone: the signed history is needed (fetch-depth: 0)")
    if git(root, "rev-parse", "--verify", "HEAD") is None:
        raise SigningError("HEAD names no commit: the signed history is needed")
    cosign = open_cosign(cosign)  # the health check, once per command
    # Not `git log`: a user's log.showSignature would add text to its output.
    commits = read_git(root, "rev-list", "--full-history", "HEAD", "--", INDEX, f"{INDEX}.bundle")
    anchor = None
    verified: dict[tuple[str, str], bool] = {}  # (index blob, bundle blob) -> valid
    blob_cache: dict[str, bytes] = {}
    def blob(blob_id: str) -> bytes:
        if blob_id not in blob_cache:
            blob_cache[blob_id] = read_git(root, "cat-file", "blob", blob_id)
        return blob_cache[blob_id]

    for commit in commits.decode().split():
        blobs = tree_blobs(root, commit)
        if INDEX not in blobs or f"{INDEX}.bundle" not in blobs:
            continue
        pair = (blobs[INDEX], blobs[f"{INDEX}.bundle"])
        index = blob(pair[0])
        if pair not in verified:
            verified[pair] = verify(blob(pair[1]), index, cosign) is None
        if not verified[pair]:
            continue
        try:
            parsed = json.loads(index)
            version = int(parsed["index_version"])
            pinned = parsed["packages"]
        except (ValueError, KeyError, TypeError):
            continue
        if anchor is None:
            anchor = Anchor(version, index, {}, {}, set(), {})
        elif version > anchor.index_version:
            anchor.index_version, anchor.index = version, index
        anchor.index_bundles.setdefault(index_bundle_url(index), set()).add(blob(pair[1]))
        for name, entry in pinned.items():
            if str(entry.get("url")).startswith(f"{COPIES}/"):
                anchor.copies.add(entry["url"])
            blob_id = blobs.get(f"packages/{name}.json")
            data = blob(blob_id) if blob_id else None
            if data is None or hashlib.sha256(data).hexdigest() != entry.get("sha256") or len(data) != entry.get("size"):
                continue  # this commit re-holds the index beside other metadata; the one that signed it holds it
            try:
                releases = [
                    ((name, r["version"], r["build"]), (r["url"], r["sha256"], r["size"]))
                    for r in json.loads(data)["versions"]
                ]
            except (ValueError, KeyError, TypeError) as error:
                # Signed metadata that does not parse: fail closed, never drop its releases.
                raise SigningError(f"packages/{name}.json signed at {commit[:12]} does not parse: {error!r}") from error
            for key, record in releases:
                anchor.releases.setdefault(key, set()).add(record)
                anchor.urls.setdefault(record[0], key)
    return anchor


def tree_blobs(root: Path, commit: str, paths: tuple[str, ...] = (INDEX, f"{INDEX}.bundle", "packages/")) -> dict[str, str]:
    """path -> blob id at `commit` for index.json, its bundle and packages/*,
    from one NUL-separated ls-tree (no path quoting)."""
    listing = read_git(root, "ls-tree", "-z", commit, "--", *paths)
    blobs = {}
    for entry in listing.split(b"\0"):
        meta, _, path = entry.partition(b"\t")
        fields = meta.split()
        if len(fields) == 3 and fields[1] == b"blob":
            blobs[path.decode("utf-8", "surrogateescape")] = fields[2].decode()
    return blobs


def package_blobs(root: Path, commit: str) -> dict[str, str]:
    return tree_blobs(root, commit, ("packages/",))


def committed_bundles(root: Path) -> list[str]:
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in (".git", ".worktrees")]
        for name in filenames:
            if name.endswith(".bundle"):
                found.append(Path(dirpath, name).relative_to(root).as_posix())
    return sorted(found)


def provenance_problem(root: Path, archive: Archive, mainline: set[str]) -> str | None:
    """Why a pending archive is not one a Publish Package run on main produced, or None.

    Exactly one commit in HEAD's history may touch the archive: a Publish
    Package commit (PUBLISHER, PUBLISH_MESSAGE naming the package, one parent)
    on main's first-parent line, whose packages/<name>.json holds the release
    record as it is now. So an archive a pull request adds or changes, one
    brought in by a merge, or one relabelled since it was published is never
    signed. Only the archive's identity (version, build, sha256, size) must
    match its publish: other fields of the record (depends, yanked) may change
    by a reviewed pull request, and the signed index covers them by hash.
    A path any other commit ever touched (a reverted publish, say) stays
    refused: publish a new build instead.
    """
    # Literal pathspec, and no user log config (log.follow, showSignature)
    # that would change what git prints.
    no_config = ("-c", "log.follow=false", "-c", "log.showSignature=false")
    commits = (
        git(root, *no_config, "log", "--full-history", "--format=%H", "HEAD", "--", f":(literal){archive.path}") or b""
    ).split()
    where = f"{archive.path}: not a Publish Package archive"
    if len(commits) != 1:
        hint = " (publish a new build)" if len(commits) > 1 else ""
        return f"{where}: {len(commits)} commits touch it, only the publish may{hint}"
    commit = commits[0].decode()
    meta = git(root, *no_config, "show", "-s", "--format=%P%x00%cn <%ce>%x00%B", commit)
    if meta is None:
        return f"{where}: cannot read commit {commit[:12]}"
    parents, committer, message = meta.decode("utf-8", "surrogateescape").split("\0", 2)
    # Defence in depth: a merge that brings the archive in touches it too,
    # so the count above already refuses a commit off the first-parent line.
    if commit not in mainline:
        return f"{where}: commit {commit[:12]} is not on main's first-parent line"
    if len(parents.split()) != 1:
        return f"{where}: commit {commit[:12]} has {len(parents.split())} parents, a publish has one"
    if committer != PUBLISHER:
        return f"{where}: commit {commit[:12]} was committed by {committer}"
    match = PUBLISH_MESSAGE.fullmatch(message.rstrip("\n") + "\n")
    if match is None or archive.package not in match.group(1).split(", "):
        return f"{where}: commit {commit[:12]} is not 'chore: publish' of {archive.package}"
    blob_id = tree_blobs(root, commit, (f"packages/{archive.package}.json",)).get(f"packages/{archive.package}.json")
    data = git(root, "cat-file", "blob", blob_id) if blob_id else None
    try:
        records = json.loads(data)["versions"] if data is not None else []
        published = [r for r in records if r.get("url") == archive.path]
    except (ValueError, KeyError, TypeError, AttributeError):
        published = []
    record = (archive.version, archive.build, archive.sha256, archive.size)
    if [(r.get("version"), r.get("build"), r.get("sha256"), r.get("size")) for r in published] != [record]:
        return f"{where}: its record differs from the one commit {commit[:12]} published"
    return None


def read_legacy(path: Path | None) -> dict[str, str]:
    """Legacy entries: bundle path -> sha256 of the archive it may sign."""
    if path is None or not path.exists():
        return {}
    entries = {}
    for line in path.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        fields = line.split()
        if len(fields) != 2:
            raise SigningError(f"legacy entry {line!r}: expected '<bundle path> <archive sha256>'")
        entries[fields[0]] = fields[1]
    return entries


@dataclass
class CheckResult:
    problems: list[str]
    valid: int = 0
    legacy: int = 0  # unsigned archives the legacy list allows (first run only)
    pending: int = 0  # unsigned archives the signed index does not list yet
    to_sign: list[str] = field(default_factory=list)
    anchor: Anchor | None = None
    index_signed: bool = False  # index.json.bundle is valid for index.json


def check(root: Path, legacy: dict[str, str], cosign: "str | Cosign | None" = None) -> CheckResult:
    cosign = open_cosign(cosign)
    anchor = find_anchor(root, cosign)
    result = CheckResult([], anchor=anchor)
    problems = result.problems
    archives = published_archives(root)
    expected = {f"{INDEX}.bundle"} | {f"{archive.path}.bundle" for archive in archives}
    bundles = committed_bundles(root)
    named = [path for path in bundles if path.startswith(f"{INDEX_BUNDLES}/")]
    for bundle_rel in bundles:
        if bundle_rel not in expected and bundle_rel not in named:
            problems.append(f"{bundle_rel}: no index.json or published archive to sign")
    if anchor is not None and legacy:
        problems.append("legacy list must be empty once a signed index.json exists")
    for entry in sorted(set(legacy) - expected):
        problems.append(f"legacy entry {entry}: not a bundle path this repository expects")

    # index.json
    index_bundle = root / f"{INDEX}.bundle"
    index_bytes = (root / INDEX).read_bytes()
    if index_bundle.is_symlink() or not index_bundle.is_file():
        problems.append(f"{INDEX}.bundle: missing")
    elif anchor is None and index_bundle.read_bytes() == PLACEHOLDER:
        result.legacy += 1  # before the first signed index
    else:
        problem = verify(index_bundle.read_bytes(), index_bytes, cosign)
        if problem:
            problems.append(f"{INDEX}.bundle: {problem}")
        else:
            result.valid += 1
            result.index_signed = True
            version = json.loads(index_bytes)["index_version"]
            # A different signed index at the same version counts as a rollback
            # too: a client that cached the other one would refuse it.
            if anchor is not None and (
                version < anchor.index_version or (version == anchor.index_version and index_bytes != anchor.index)
            ):
                problems.append(
                    f"{INDEX}: index_version {version} rolls back the signed index_version {anchor.index_version}"
                )

    # Signatures kept under their index's hash. An old one may be deleted.
    for path in named:
        signatures = set(anchor.index_bundles.get(path, ())) if anchor else set()
        if result.index_signed and path == index_bundle_url(index_bytes):
            signatures.add(index_bundle.read_bytes())
        if (root / path).is_symlink() or (root / path).read_bytes() not in signatures:
            problems.append(f"{path}: not the signature of the signed index it is named after")

    # packages/ as committed (.gitattributes can make the checkout differ): only
    # regular files, as Release's push job demands. A copy is named by its own
    # hash, and is kept once a signed index named it.
    committed = set()
    for entry in read_git(root, "ls-tree", "-r", "-z", "HEAD", "packages/").split(b"\0")[:-1]:
        mode, _, blob_id, path = entry.decode("utf-8", "surrogateescape").replace("\t", " ", 1).split(" ", 3)
        committed.add(path)
        if mode != "100644":
            problems.append(f"{path}: not a regular file (mode {mode})")
        elif path.startswith(f"{COPIES}/") and path != metadata_url(hashlib.sha256(read_git(root, "cat-file", "blob", blob_id)).hexdigest()):
            problems.append(f"{path}: not a metadata file named by its sha256")
    for url in sorted(anchor.copies - committed if anchor else ()):
        problems.append(f"{url}: deleted, but a signed index names it; restore it")

    # archives
    signed_urls = anchor.urls if anchor else {}
    mainline: set[str] | None = None  # main's first-parent commits, read once if needed
    for archive in archives:
        bundle_rel = f"{archive.path}.bundle"
        bundle = root / bundle_rel
        previously_signed = anchor is not None and archive.key in anchor.releases
        if previously_signed and (archive.path, archive.sha256, archive.size) not in anchor.releases[archive.key]:
            problems.append(f"{archive.path}: {archive.key} changed after it was signed; publish a new build")
            continue
        if signed_urls.get(archive.path, archive.key) != archive.key:
            problems.append(f"{archive.path}: already signed as {signed_urls[archive.path]}")
            continue
        if bundle.is_symlink():
            problems.append(f"{bundle_rel}: is a symlink")
            continue
        present = bundle.is_file()
        data = bundle.read_bytes() if present else None
        if bundle_rel in legacy and anchor is None and (not present or data == PLACEHOLDER):
            if legacy[bundle_rel] != archive.sha256:
                problems.append(f"{bundle_rel}: the legacy entry pins sha256 {legacy[bundle_rel]}, the archive is {archive.sha256}")
            else:
                result.legacy += 1
                result.to_sign.append(archive.path)
            continue
        if not present:
            if previously_signed:
                problems.append(f"{bundle_rel}: deleted after {archive.key} was signed")
            else:
                if mainline is None:
                    mainline = set((git(root, "rev-list", "--first-parent", "HEAD") or b"").decode().split())
                problem = provenance_problem(root, archive, mainline)
                if problem:
                    problems.append(problem)
                else:
                    result.pending += 1
                    result.to_sign.append(archive.path)
            continue
        problem = verify(data, (root / archive.path).read_bytes(), cosign)
        if problem:
            problems.append(f"{bundle_rel}: {problem}")
        else:
            result.valid += 1
    return result


def plan(root: Path, legacy: dict[str, str] | None = None, cosign: str | None = None) -> list[str]:
    """Archives that may be signed now: pending releases, and legacy entries
    before the first signed index. Refuses on any check problem, so a path
    that was signed before is never signed again."""
    result = check(root, legacy or {}, cosign)
    if result.problems:
        raise SigningError("refusing to sign: " + "; ".join(result.problems))
    return result.to_sign


def prune_legacy(root: Path, legacy_path: Path) -> list[str]:
    lines = legacy_path.read_text().splitlines()
    header = [line for line in lines if line.startswith("#")]
    remaining = []
    for line in lines:
        fields = line.split("#", 1)[0].split()
        if not fields:
            continue
        bundle = root / fields[0]
        payload = root / fields[0].removesuffix(".bundle")
        if bundle.is_file() and payload.is_file() and bundle_problem(bundle.read_bytes(), payload.read_bytes()) is None:
            continue
        remaining.append(line)
    legacy_path.write_text("\n".join(header + remaining) + "\n")
    return remaining


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo-root", type=Path, default=Path("."))
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--legacy", type=Path, help="the legacy placeholder list")
    common.add_argument("--cosign", help="cosign binary: also run cosign verify-blob")
    sub = parser.add_subparsers(dest="command", required=True)
    regen = sub.add_parser("regenerate-index", parents=[common])
    regen.add_argument("--now", required=True)
    sub.add_parser("plan", parents=[common])
    chk = sub.add_parser("check", parents=[common])
    chk.add_argument("--strict", action="store_true", help="also fail on legacy or pending unsigned bundles, or without the hash-named index signature")
    sub.add_parser("prune-legacy", parents=[common])
    args = parser.parse_args(argv)
    root = args.repo_root
    try:
        legacy = read_legacy(args.legacy)
        if args.command == "regenerate-index":
            index = regenerate_index(root, parse_time(args.now), legacy, args.cosign)
            print(f"index_version {index['index_version']}, expires_at {index['expires_at']}")
        elif args.command == "plan":
            for path in plan(root, legacy, args.cosign):
                print(path)
        elif args.command == "check":
            result = check(root, legacy, args.cosign)
            for problem in result.problems:
                print(f"error: {problem}", file=sys.stderr)
            if result.problems:
                return 1
            if args.strict and (result.legacy or result.pending):
                print(f"error: {result.legacy} legacy and {result.pending} pending bundles are unsigned", file=sys.stderr)
                return 1
            missing = unresolved(root, json.loads((root / INDEX).read_bytes())) if args.strict else []
            if missing:
                print(f"error: {INDEX} names no metadata copy for {', '.join(missing)}", file=sys.stderr)
                return 1
            if args.strict and not (root / index_bundle_url((root / INDEX).read_bytes())).is_file():
                print(f"error: no signature named by the hash of {INDEX}", file=sys.stderr)
                return 1
            if result.valid + result.legacy + result.pending == 0:
                print("error: no bundle checked", file=sys.stderr)
                return 1
            print(f"ok: {result.valid} valid bundles, {result.legacy} legacy placeholders, {result.pending} pending archives")
        elif args.command == "prune-legacy":
            if args.legacy is None:
                raise SigningError("prune-legacy needs --legacy")
            remaining = prune_legacy(root, args.legacy)
            print(f"{len(remaining)} legacy placeholder entries remain")
    except SigningError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
