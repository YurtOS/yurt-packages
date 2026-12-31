#!/usr/bin/env python3
"""Make the source archives of the copyleft packages that Publish Package publishes.

  check  before a build: the table (source_archives.toml) still matches the packages' recipes
  make   after it: write <name>-<version>-<build>-source.tar.gz for each package that needs one,
         and notes.md, which says for every package where its source is

Both stop with an error if anything is missing or differs; the package is then not published.
A recipe is read from the commit that yurt-ports is on, never from its working tree. It has no build
number: make takes the plan's releases (build_number.py).
"""

from __future__ import annotations

import argparse
import hashlib
import re
import shutil
import subprocess
import tarfile
import tempfile
import tomllib
from pathlib import Path

from build_number import NumberError, release_of

COPYLEFT = re.compile(r"GPL|MPL|EPL|CDDL|EUPL")
# How a recipe names a shared script: "$REPO_ROOT/scripts/x.sh", "# shellcheck source=scripts/x.sh".
SHARED = re.compile(rb"(?:\$\{?REPO_ROOT\}?/|source=(?:\.\./)*)(scripts/[\w./-]+)")


def fail(message: str):
    raise SystemExit(f"::error::{message}")


def sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def files_in(directory: Path) -> list[Path]:
    return sorted(path for path in directory.rglob("*") if path.is_file())


class Table:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.text = path.read_text()
        self.entries = tomllib.loads(self.text)
        self.no_copyleft = self.entries.pop("no_copyleft")

    def line(self, name: str, key: str) -> str:
        """Where the table says `key` of the package, as file:line."""
        if key == "no_copyleft":
            at = self.text.index(f'"{name}"')
        else:
            at = self.text.index(f"\n{key} = ", self.text.index(f"\n[{name}]\n")) + 1
        return f"{self.path}:{self.text.count(chr(10), 0, at) + 1}"


class Ports:
    """The recipes in yurt-ports' commit, exported to a directory."""

    def __init__(self, checkout: Path, to: Path) -> None:
        self.root = to
        git = ["git", "-C", str(checkout)]
        self.commit = subprocess.run([*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
        subprocess.run([*git, "archive", "-o", str(to / "export.tar"), "HEAD", "ports", "scripts"], check=True)
        with tarfile.open(to / "export.tar") as tar:
            tar.extractall(to, filter="data")

    def manifest(self, name: str) -> dict:
        path = self.root / "ports" / name / "yurt-pack.toml"
        if not path.is_file():
            fail(f"yurt-ports has no ports/{name}/yurt-pack.toml")
        return tomllib.loads(path.read_text())

    def text(self, name: str) -> bytes:
        return b"\n".join(path.read_bytes() for path in files_in(self.root / "ports" / name))

    def url(self, name: str) -> str:
        path = self.root / "ports" / name / "port.toml"
        found = re.search(r'^url = "([^"]+)"$', path.read_text(), re.M) if path.is_file() else None
        if not found:
            fail(f"yurt-ports' ports/{name}/port.toml has no url, so its source is unknown")
        return found[1]

    def copy_recipe(self, names: list[str], to: Path) -> None:
        """The ports' files, and the shared scripts they use, at their paths in yurt-ports."""
        for name in names:
            shutil.copytree(self.root / "ports" / name, to / "ports" / name)
        todo = files_in(to)
        while todo:
            for script in SHARED.findall(todo.pop().read_bytes()):
                source, target = self.root / script.decode(), to / script.decode()
                if source.is_file() and not target.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)
                    todo.append(target)


def check(table: Table, ports: Ports, name: str) -> None:
    license = str(ports.manifest(name)["license"])
    if name in table.no_copyleft:
        if COPYLEFT.search(license):
            fail(f"{name}'s license is {license}, but {table.line(name, 'no_copyleft')} says it has no copyleft part: "
                 "move it to an entry that names its source")
        return
    if name not in table.entries:
        fail(f"{name} is not in {table.path}: add it to no_copyleft, or add an entry that names its source")
    entry = table.entries[name]
    if "made_for" in entry and entry["made_for"].encode() not in ports.text(name):
        fail(f"{table.line(name, 'made_for')}: ports/{name} no longer contains made_for ({entry['made_for'].strip()}): "
             "look up the versions it has now, then update made_for and files")
    for port in entry.get("ports", []):
        ports.url(port)
        if not re.search(rb"\b[0-9a-f]{64}\b", ports.text(port)):
            fail(f"yurt-ports' ports/{port} has no sha256 for its source")


def read_package(package: Path, wanted: list[str]) -> tuple[list[str], dict[str, str]]:
    """The names of the package's files, and the text of the wanted ones."""
    names, texts = [], {}
    with subprocess.Popen(["zstd", "-dc", str(package)], stdout=subprocess.PIPE) as zstd:
        with tarfile.open(fileobj=zstd.stdout, mode="r|") as tar:
            for member in tar:
                if member.isfile():
                    name = member.name.removeprefix("./")
                    names.append(name)
                    if name in wanted:
                        texts[name] = tar.extractfile(member).read().decode()
        zstd.stdout.read()
    if zstd.returncode:
        fail(f"cannot read {package.name}")
    return names, texts


def download(url: str, to: Path) -> Path:
    path = to / url.rsplit("/", 1)[1]
    if path.exists():
        fail(f"two source files are named {path.name}")
    # Some curl versions exit 0 on a missing file:// URL when --retry is given.
    if subprocess.run(["curl", "-fsSL", "--retry", "3", "-o", str(path), url]).returncode or not path.is_file():
        fail(f"cannot download {url}")
    return path


def fetch_commit(repo: str, commit: str, to: Path) -> Path:
    name = f"{repo.rsplit('/', 1)[1]}-{commit}"
    path = to / f"{name}.tar.gz"
    with tempfile.TemporaryDirectory() as clone:
        for command in (
            ["init", "-q"],
            ["fetch", "-q", "--depth", "1", repo, commit],
            ["archive", f"--prefix={name}/", "-o", str(path), commit],
        ):
            if subprocess.run(["git", "-C", clone, *command]).returncode:
                fail(f"cannot fetch {repo} at {commit}")
    return path


def make(table: Table, ports: Ports, name: str, releases: str, packages: Path, out: Path) -> str:
    """Write the package's archive, if it needs one. Returns its line of notes.md."""
    manifest = ports.manifest(name)
    try:
        release = f"{name}-{manifest['version']}-{release_of(releases, name, manifest['version'])}"
    except NumberError as error:
        fail(str(error))
    package = packages / f"{release}.yurtpkg"
    if not package.is_file():
        fail(f"no {package.name}")
    note = f"| {release} | `{sha256(package)}` |"
    if name in table.no_copyleft:
        return f"{note} no copyleft part |"

    entry = table.entries[name]
    contains = entry.get("contains", {})
    names, texts = read_package(package, [*contains, entry.get("record")])
    for path, text in contains.items():
        if text not in texts.get(path, ""):
            fail(f"{table.line(name, 'contains')}: {package.name}'s {path} does not contain {text.strip()!r}: "
                 "check which source it has now, then update contains")
    carried = ""
    if "in_package" in entry:
        for path in entry["in_package"]:
            if not any(n.startswith(path) if path.endswith("/") else n == path for n in names):
                fail(f"{table.line(name, 'in_package')}: {package.name} does not carry its source at {path}")
        carried = f"in the package: {', '.join(entry['in_package'])}"
        if not entry.keys() & {"ports", "files", "git"}:
            return f"{note} {carried} |"

    unmodified = []
    for key in entry.get("unmodified", []):
        found = re.search(rf"^{key}=(.+)$", texts.get(entry["record"], ""), re.M)
        if not found:
            fail(f"{table.line(name, 'unmodified')}: {package.name}'s {entry['record']} has no {key}")
        unmodified.append(found[0])

    top = f"{release}-source"
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        upstream = root / "upstream"
        upstream.mkdir()
        origins = []
        for port in entry.get("ports", []):
            url = ports.url(port)
            path = download(url, upstream)
            if sha256(path).encode() not in ports.text(port):
                fail(f"{url} has sha256 {sha256(path)}, which is not in yurt-ports' ports/{port}")
            origins.append((path, url))
        for file in entry.get("files", []):
            path = download(file["url"], upstream)
            if sha256(path) != file["sha256"]:
                fail(f"{file['url']} has sha256 {sha256(path)}, not {file['sha256']} ({table.line(name, 'files')})")
            origins.append((path, file["url"]))
        for source in entry.get("git", []):
            commits = set(re.findall(source["commit"], texts.get(entry["record"], "")))
            if len(commits) != 1:
                fail(f"{table.line(name, 'git')}: {package.name}'s {entry['record']} does not name one commit "
                     f"of {source['repo']}")
            commit = commits.pop()
            origins.append((fetch_commit(source["repo"], commit, upstream), f"{source['repo']} at commit {commit}"))
        if entry.get("ports"):
            ports.copy_recipe(entry["ports"], root / "recipe")

        (root / "README.md").write_text(readme(release, sha256(package), manifest["license"], ports.commit, origins, unmodified, entry))
        sums = "".join(f"{sha256(path)}  {path.relative_to(root)}\n" for path in files_in(root))
        (root / "SHA256SUMS").write_text(sums)
        with tarfile.open(out / f"{top}.tar.gz", "w:gz") as tar:
            for path in files_in(root):
                tar.add(path, f"{top}/{path.relative_to(root)}", filter=no_owner)
    return f"{note} {top}.tar.gz{'; ' + carried if carried else ''} |"


def no_owner(member: tarfile.TarInfo) -> tarfile.TarInfo:
    member.uid = member.gid = 0
    member.uname = member.gname = "root"
    return member


def readme(release: str, package_sha256: str, license: str, commit: str, origins: list, unmodified: list, entry: dict) -> str:
    lines = [
        f"# Source of the copyleft parts of {release}",
        "",
        f"For `{release}.yurtpkg`, sha256 `{package_sha256}`. License of the package: {license}.",
        "",
        "`upstream/` holds the files as their projects publish them:",
        "",
        *(f"- `{path.name}`: {origin}\n  sha256 `{sha256(path)}`" for path, origin in origins),
        "",
    ]
    if unmodified:
        lines += [f"The unmodified source that the patches above apply to: {', '.join(unmodified)}.", ""]
    if entry.get("ports"):
        lines += [
            f"`recipe/` holds Yurt's patches and build scripts, the yurt-ports files at commit `{commit}`.",
            "To build, set `YURT_TOOLCHAIN_ROOT` to the Yurt guest SDK and run `ports/<name>/scripts/build.sh` there.",
            "",
        ]
    return "\n".join([*lines, "`SHA256SUMS` lists every other file.", ""])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("check", "make"):
        sub = commands.add_parser(command)
        sub.add_argument("--table", type=Path, default=Path(__file__).with_suffix(".toml"))
        sub.add_argument("--ports", type=Path, required=True, help="a yurt-ports checkout")
        if command == "make":
            sub.add_argument("--releases", required=True, help="what the plan publishes: name/version/build ...")
            sub.add_argument("--packages", type=Path, required=True, help="the directory of the built .yurtpkg files")
            sub.add_argument("--out", type=Path, required=True)
        sub.add_argument("names", nargs="+")
    args = parser.parse_args()

    table = Table(args.table)
    with tempfile.TemporaryDirectory() as tmp:
        ports = Ports(args.ports, Path(tmp))
        for name in args.names:
            check(table, ports, name)
        if args.command == "make":
            args.out.mkdir(parents=True, exist_ok=True)
            notes = [make(table, ports, name, args.releases, args.packages, args.out) for name in args.names]
            (args.out / "notes.md").write_text(
                "Source of the copyleft parts of the packages that one Publish Package run published.\n\n"
                "| package | sha256 of the .yurtpkg | source |\n| --- | --- | --- |\n" + "\n".join(notes) + "\n"
            )


if __name__ == "__main__":
    main()
