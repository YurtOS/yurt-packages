"""The clone actions/checkout makes, from a step's `with`, for the tests that run a push job.

The same git commands as the pinned actions/checkout v7.0.1: with `sparse-checkout` it fetches
with `--filter=blob:none` and sets the directories in cone mode, so every file elsewhere is
neither on disk nor in the clone's object store.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path


def checkout_like_actions(git: Callable[..., str], origin: Path, dest: Path, options: dict, commit: str) -> None:
    """Check out `commit` of the bare repository `origin` into `dest`, on a branch main."""
    # GitHub serves partial clones; a bare repository does only when told to.
    git("config", "uploadpack.allowFilter", "true", cwd=origin)
    git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=origin)
    sparse = options.get("sparse-checkout", "").split()
    fetch = ["fetch", "-q", "--no-tags", *(["--filter=blob:none"] if sparse else [])]
    git("init", "-q", str(dest))
    git("remote", "add", "origin", f"file://{origin}", cwd=dest)
    if options.get("fetch-depth") == 0:
        git(*fetch, "origin", "+refs/heads/*:refs/remotes/origin/*", cwd=dest)
    else:
        git(*fetch, "--depth=1", "origin", f"+{commit}:refs/remotes/origin/main", cwd=dest)
    if sparse:
        git("sparse-checkout", "set", *sparse, cwd=dest)
    git("checkout", "-q", "--force", "-B", "main", commit, cwd=dest)


def missing_objects(git: Callable[..., str], clone: Path) -> list[str]:
    """The objects of the clone's HEAD that it does not have (asking fetches none)."""
    listed = git("rev-list", "--objects", "--missing=print", "--no-walk", "HEAD", cwd=clone).splitlines()
    return [line[1:] for line in listed if line.startswith("?")]
