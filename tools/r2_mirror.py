"""Copy the package repository to the Cloudflare R2 bucket behind https://packages.yurtos.com.

    R2_ACCOUNT_ID=... R2_ACCESS_KEY_ID=... R2_SECRET_ACCESS_KEY=... python3 -I tools/r2_mirror.py

Uploads what the bucket lacks or has with other bytes, in an order that lets a client that reads the
mirror in the middle of a run find every file its index names: index.json goes last. `wheels/` is not in
git: mirror.yml puts the newest wheels and their page there. The first error
stops the run; the next run continues from there. Nothing is ever deleted. Standard library only.

One listing (a request per 1000 objects) says what is already there: the ETag of an object uploaded
in one piece, as every upload here is, is its MD5.
"""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
import re
import sys
import time
import urllib.parse
import xml.etree.ElementTree as ElementTree
from collections.abc import Callable
from pathlib import Path

BUCKET = "yurt-packages"
NO_CACHE = "no-cache"
IMMUTABLE = "public, max-age=31536000, immutable"
# The upload order, with each group's Cache-Control. An immutable file is never replaced: browsers
# may keep the old bytes for a year.
GROUPS = (
    ("wheels/*/*.whl", IMMUTABLE),
    ("wheels/3.14/index.html", NO_CACHE),
    ("artifacts/**/*.yurtpkg", IMMUTABLE),
    ("artifacts/**/*.yurtpkg.bundle", NO_CACHE),
    ("packages/by-hash/*.json", IMMUTABLE),
    ("index-bundles/*.bundle", IMMUTABLE),
    ("packages/*.json", NO_CACHE),
    ("index.json.bundle", NO_CACHE),
    ("index.json", NO_CACHE),
)
# pip reads a page of links only when its type is HTML.
TYPES = {".json": "application/json", ".html": "text/html; charset=utf-8"}


class MirrorError(Exception):
    pass


def authorization(
    method: str, path: str, query: str, headers: dict[str, str], key_id: str, secret: str, region: str
) -> str:
    """The AWS Signature Version 4 header for S3. `path` is already percent-encoded, `query` also sorted,
    and `headers` (lower-case names) are the ones to sign; they include x-amz-date."""
    names = ";".join(sorted(headers))
    canonical = "\n".join(
        [
            method,
            path,
            query,
            *(f"{name}:{headers[name].strip()}" for name in sorted(headers)),
            "",
            names,
            headers["x-amz-content-sha256"],
        ]
    )
    moment = headers["x-amz-date"]
    scope = f"{moment[:8]}/{region}/s3/aws4_request"
    to_sign = f"AWS4-HMAC-SHA256\n{moment}\n{scope}\n{hashlib.sha256(canonical.encode()).hexdigest()}"
    key = f"AWS4{secret}".encode()
    for part in (*scope.split("/"), to_sign):
        key = hmac.digest(key, part.encode(), "sha256")
    return f"AWS4-HMAC-SHA256 Credential={key_id}/{scope},SignedHeaders={names},Signature={key.hex()}"


class Bucket:
    def __init__(
        self,
        host: str,
        name: str,
        key_id: str,
        secret: str,
        tls: bool = True,
        pauses: tuple[float, ...] = (2, 10, 30),
    ) -> None:
        self.host, self.name, self.key_id, self.secret = host, name, key_id, secret
        self.connection = http.client.HTTPSConnection if tls else http.client.HTTPConnection
        self.pauses = pauses

    def request(
        self, method: str, key: str = "", query: str = "", body: bytes = b"", headers: dict[str, str] | None = None
    ) -> tuple[int, bytes, str]:
        """(status, body, ETag). A lost connection, 429 and 5xx are tried again after a pause."""
        path = urllib.parse.quote(f"/{self.name}/{key}" if key else f"/{self.name}")
        for pause in (*self.pauses, None):
            signed = {
                "host": self.host,
                "x-amz-content-sha256": hashlib.sha256(body).hexdigest(),
                "x-amz-date": time.strftime("%Y%m%dT%H%M%SZ", time.gmtime()),
                **(headers or {}),
            }
            auth = authorization(method, path, query, signed, self.key_id, self.secret, "auto")
            connection = self.connection(self.host, timeout=120)
            try:
                target = f"{path}?{query}" if query else path
                connection.request(method, target, body or None, {**signed, "authorization": auth})
                response = connection.getresponse()
                answer = response.status, response.read(), response.getheader("ETag", "")
                if answer[0] != 429 and answer[0] < 500:
                    return answer
                problem = describe(answer[0], answer[1])
            except (OSError, http.client.HTTPException) as error:
                problem = type(error).__name__
            finally:
                connection.close()
            if pause is not None:
                time.sleep(pause)
        raise MirrorError(f"{method} {key or 'listing'}: {problem}, {len(self.pauses) + 1} times")

    def list(self) -> dict[str, tuple[int, str]]:
        """key -> (size, ETag) of every object."""
        found: dict[str, tuple[int, str]] = {}
        token = None
        while True:
            query = {"list-type": "2", **({"continuation-token": token} if token else {})}
            encoded = urllib.parse.urlencode(sorted(query.items()), quote_via=urllib.parse.quote, safe="")
            status, body, _ = self.request("GET", query=encoded)
            if status != 200:
                raise MirrorError(f"listing the bucket: {describe(status, body)}")
            page = ElementTree.fromstring(body)
            for item in page.iterfind("{*}Contents"):
                found[item.findtext("{*}Key", "")] = (
                    int(item.findtext("{*}Size", "-1")),
                    item.findtext("{*}ETag", ""),
                )
            token = page.findtext("{*}NextContinuationToken")
            if page.findtext("{*}IsTruncated") != "true":
                return found
            if not token:
                raise MirrorError("listing the bucket: a page is missing")

    def get(self, key: str) -> bytes:
        status, body, _ = self.request("GET", key)
        if status != 200:
            raise MirrorError(f"GET {key}: {describe(status, body)}")
        return body

    def put(self, key: str, body: bytes, cache: str, replaces: str | None) -> None:
        """Upload only if the object is still the one listed (`replaces`, its ETag; None: absent)."""
        headers = {
            "cache-control": cache,
            "content-type": TYPES.get(Path(key).suffix, "application/octet-stream"),
            **({"if-match": replaces} if replaces else {"if-none-match": "*"}),
        }
        status, answer, _ = self.request("PUT", key, body=body, headers=headers)
        if status == 412:
            # Either someone else wrote it, or an earlier try arrived although its answer was lost.
            if self.request("HEAD", key)[2] == etag(body):
                return
            raise MirrorError(f"{key} changed in the bucket during this run; it was not replaced")
        if status != 200:
            raise MirrorError(f"PUT {key}: {describe(status, answer)}")


def describe(status: int, body: bytes) -> str:
    """The status and S3's error code. Never the whole answer: it can repeat the request."""
    code = re.search(rb"<Code>(\w+)</Code>", body)
    return f"{status} {code[1].decode()}" if code else str(status)


def etag(data: bytes) -> str:
    return f'"{hashlib.md5(data, usedforsecurity=False).hexdigest()}"'


def index_version(data: bytes, where: str) -> int:
    try:
        version = json.loads(data)["index_version"]
    except (ValueError, KeyError, TypeError):
        version = None
    if type(version) is not int:
        raise MirrorError(f"{where} index.json has no index_version")
    return version


def files(root: Path) -> list[tuple[str, str]]:
    """(key, Cache-Control) of every file to mirror, in upload order."""
    found = []
    for pattern, cache in GROUPS:
        for path in sorted(root.glob(pattern)):
            key = path.relative_to(root).as_posix()
            if not path.is_file() or path.resolve() != root.resolve() / key:
                raise MirrorError(f"{key} is not a regular file")
            found.append((key, cache))
    return found


def check_checkout(root: Path, keys: set[str]) -> None:
    """The index, its signature and the metadata it names must belong together."""
    index = (root / "index.json").read_bytes() if "index.json" in keys else b""
    index_version(index, "the checkout's")
    named = f"index-bundles/{hashlib.sha256(index).hexdigest()}.bundle"
    if not {named, "index.json.bundle"} <= keys or (root / named).read_bytes() != (
        root / "index.json.bundle"
    ).read_bytes():
        raise MirrorError(f"index.json.bundle is not the signature of index.json ({named})")
    for package in json.loads(index)["packages"].values():
        if package["url"] not in keys:
            raise MirrorError(f"{package['url']}, named by index.json, is missing")
    for key in keys:
        if key.startswith("packages/by-hash/"):
            if hashlib.sha256((root / key).read_bytes()).hexdigest() != Path(key).stem:
                raise MirrorError(f"{key} does not have the sha256 in its name")


def mirror(root: Path, bucket: Bucket, log: Callable[[str], None] = print) -> None:
    wanted = files(root)
    check_checkout(root, {key for key, _ in wanted})
    present = bucket.list()

    # Everything is compared before anything is uploaded, so a refusal leaves the mirror as it was.
    changed = []
    for key, cache in wanted:
        data = (root / key).read_bytes()
        if present.get(key) == (len(data), etag(data)):
            continue
        if key in present and cache == IMMUTABLE:
            raise MirrorError(f"{key} has other bytes in the bucket, and such a file must never change")
        if key in present and key == "index.json":
            theirs = index_version(bucket.get(key), "the mirror's")
            if theirs >= index_version(data, "the checkout's"):
                raise MirrorError(f"the mirror already has another index.json, with index_version {theirs}")
        changed.append((key, cache))

    log(f"{len(wanted)} files, {len(changed)} to upload")
    for key, cache in changed:
        bucket.put(key, (root / key).read_bytes(), cache, present[key][1] if key in present else None)
        log(f"uploaded {key}")


def main() -> int:
    try:
        account, key_id, secret = (
            os.environ.get(name, "").strip() for name in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY")
        )
        if not re.fullmatch(r"[0-9a-f]{32}", account):
            raise MirrorError("R2_ACCOUNT_ID is not an account id (32 hex digits)")
        if not key_id or not secret:
            raise MirrorError("R2_ACCESS_KEY_ID or R2_SECRET_ACCESS_KEY is empty")
        mirror(
            Path(__file__).resolve().parent.parent,
            Bucket(f"{account}.r2.cloudflarestorage.com", BUCKET, key_id, secret),
            log=lambda line: print(line, flush=True),
        )
    except MirrorError as error:
        print(f"::error::{error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
