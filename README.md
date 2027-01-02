# yurt-packages

Signed Yurt package repository metadata and release artifacts.

This repository is the package repository consumed by `pkg update`.
Generated files must match the `yurt-pkg` client contract:

```text
index.json
index.json.bundle
index-bundles/<sha256 of index.json>.bundle
packages/<name>.json
packages/by-hash/<sha256>.json
artifacts/<name>/<version>/<name>-<version>-<build>.yurtpkg
artifacts/<name>/<version>/<name>-<version>-<build>.yurtpkg.bundle
```

Ports live in [`YurtOS/yurt-ports`](https://github.com/YurtOS/yurt-ports).
That repository owns build recipes, patches, and port scripts. CI for this
repository builds those ports, publishes package artifacts, regenerates
`packages/*.json` and `index.json`, and signs `index.json`.

`packages/<name>.json` is a package's current metadata: a publish or a yank
changes it. The signed index points at a copy, named by its sha256, that never
changes, so a publish waiting for `Release` does not break `pkg update`.

`index-bundles/` keeps each index's signature under the sha256 of that index.
Caches hold `index.json` and `index.json.bundle` apart, so for a few minutes
after a `Release` a client can get them from different releases; the hash-named
file always belongs to the index the client has. `index.json.bundle` stays for
clients that do not ask for it.

Publishing is owned by the manual `Publish Package` GitHub Actions workflow in
this repository. It runs eight jobs, each on a fresh runner:
- `plan` checks the input, the version (below) and the table of source archives,
  and records the yurt-ports and yurt-pkg commits and each package's version and
  build, before any build code runs.
- `build` checks out the source-light port from `YurtOS/yurt-ports`, builds it,
  and uploads only the `.yurtpkg`.
- `collect` takes from each build job exactly the archives of its own packages,
  or fails, and records their sha256. It runs no package code and has no token.
- `test` (`test-packages.yml`) installs the archive over the released slim image
  and uses it in a sandbox of the released CLI, with yurt-ports'
  `scripts/test-built-packages.sh`. If that fails, nothing is published. A
  package without a check in that script fails too: add one there first. For
  python-seal and python-browser, which the released CLI cannot run, the check
  is only that they install. Both
  releases are pinned in yurt-ports' `.github/ci-pins.env`, so a package that
  needs a newer kernel waits until a release with it is pinned.
- `publish` checks that archive against the port's manifest at the same
  yurt-ports commit, runs `yurt-repo-ci publish-local --reject-existing` from
  the yurt-pkg commit the build used (which must be on yurt-pkg main), commits
  the archive and its `packages/<name>.json` (nothing else may be staged), and
  uploads only a git bundle of that commit.
- `sources` makes a source archive for each package with a copyleft part, from
  `tools/source_archives.toml`, which names those parts. A package that carries
  its source itself is only checked for it.
- `source-release` publishes the archives as a release named
  `gpl-sources-<package>-<run id>-<attempt>`. `push` waits for it, so a copyleft
  package is never published without its source. If `push` then fails, the next run
  takes the same number: of two source releases with it, the one that names the
  sha256 of the published package counts. If the table no longer matches
  a recipe, the run stops before the build and names the line to update.
- `push` runs nothing but git (and, for a real publish, the pinned action that
  mints the push token) on a checkout of the run's commit. It pushes the
  bundle's commit only if it is one commit on that checkout that adds the
  package's archive at the manifest's version and build (recorded by `plan`;
  a regular file with the sha256 from `collect`) and adds or changes `packages/<name>.json` (a regular file),
  and nothing else.

`artifacts/` is about 3 GB, so only `publish`, which opens every archive, and
`Release`'s `sign` check out all of it. `plan`, `build`, `sources` and the two `push`
jobs name the directories they read in `sparse-checkout`; a step there that reads another one
must add it.

Re-publishing the same package
`version`/`build` is expected to fail before repository files are modified.
It never commits `index.json` or a bundle: `Release` does that (below).

Main may move while a package builds (a merged pull request, a `Release`
run). The push step then rebases the commit onto the new main and pushes
again, up to five times. It refuses instead, without pushing, when main changed
the package's own files since the run's checkout: `packages/<name>.json`,
anything under `artifacts/<name>/` other than the signature bundles of releases
already there, or the bundle of the archive it adds. Such a change is another
publish of the same package, or its removal; dispatch the publish again on the
new main if it should still go out.

**Publish when the version changes.** Archives are committed to git, so every
publish grows the repository for good (the Python set adds about 59 MB, and
`python-dev` another 21 MB). The run sets
the build number (`tools/build_number.py`): every recipe in yurt-ports says
`build = "local"`, and the plan takes `yurt_N`, one more than the highest
published build of that version, or `yurt_0` for a new version. The Python set
shares one number. Each job that builds or checks a recipe writes it in its own
checkout, `sources` gets it from the plan, and
the new entry in `packages/<name>.json` records the yurt-ports commit as
`ports_commit`. A run that waited while another one published one of its packages
stops in the plan: dispatch it again. Before
anything is built, the workflow's "Publish only a new version" step
(`tools/publish_policy.py`) compares the port's `yurt-pack.toml` with
`packages/<name>.json`:

- A `version`/`build` that is already published is refused, whatever the new
  archive's bytes: a release is never replaced, and `Release` never re-signs
  one. An identical rebuild has nothing to add.
- Another `build` of a published `version` is refused unless the dispatch sets
  `allow_new_build`. Set it for a packaging fix that has to ship without a
  version change, and for a Python set without a CPython version change.
- A release that pkg would not rank above the newest published one is refused
  unless the dispatch sets `allow_downgrade`. pkg picks the highest semver
  `version`, then the highest `N` of a `yurt_N` build (any other build, such as
  `1`, counts as 0), and skips yanked releases. So openssl 3.5.8 was refused
  while 4.0.0 was the newest unyanked release (it was yanked on 2026-10-31),
  and so is `0.1.1-yurt_0` next to a published `0.1.1-2`. A downgrade publish adds an archive that `pkg install` never
  picks on its own; set the input only when that is the point (to pin
  `name@version` explicitly, for example).
- A new `version`, or a package not published yet, goes ahead.

**One package format.** `pkg` reads one format version. The publish job has
yurt-pkg validate each new archive, then refuses to commit (`publish_policy.py
readable`) unless every unyanked release has the newest published `pkg`'s format.
So a format change is refused whichever goes first, `pkg` or the packages, and no
input overrides that: it needs a pull request that says how the index moves over.
One way leaves that check alone: let running publishes finish, yank every release,
publish `pkg` in the new format, then republish the rest. The `test` job installs
published packages, which are then all yanked, so the pull request must also say
how the first ones are tested. Start no other publish
until the new `pkg` is published. From the first `Release` after the yank, a
package cannot be installed until it is republished, and an installed `pkg` can
read none of the new releases, its own upgrade included.

**Tokens.** `build` reads the private repositories with `PACKAGE_READ_TOKEN`,
a repository secret: a fine-grained token with Contents: read on yurt-ports,
yurt-pkg, yurtos-kernel, yurt-toolchain and yurt-rust (the guest SDK
installer fetches both releases), yurt-node, yurt-go, yurt-clang, yurt-pypi and
yurt-sandbox (the pinned CLI for the Reference LAPACK build). `Publish
Wheelhouse` reads yurt-pypi with the same token (see
[Python wheels](#python-wheels)).
`plan` and `publish` read yurt-ports and yurt-pkg with it, `sources` reads
yurt-ports, and `collect` has no token. `test` fetches those two, the
CLI and the image with it, in steps before the one that uses the packages; its
`GITHUB_TOKEN` has no permissions. The push to `main` uses an
installation token of the writer app (see [Writing to main](#writing-to-main)):
only `push` runs in the `main-writer` environment that holds the app's key,
its next-to-last step mints the token, and only its last step gets it.
`publish`, which builds and runs yurt-repo-ci and its crates' build scripts,
never sees either. No job's `GITHUB_TOKEN` can write. Every checkout keeps no credential
(`persist-credentials: false`).

**Dry run.** `dry_run: true` builds, checks, commits and verifies the commit
as a real publish does, and stops before the push: the package never reaches
main. A dry run may be dispatched from any branch, which is how a change to
this workflow is tried before it merges. `Release` follows only runs on main,
dry or not: one after a dry run on main finds nothing new to sign, but still
commits a renewed index to main. Dispatch dry runs from a branch to avoid
that. Real publishes run one at a time in the `publish-package` concurrency
group; each dry run gets a group of its own, so it never replaces a waiting
publish or holds the group for a long build.

Each package builds from the yurt-ports port of the same name, at yurt-ports
main's head or at the `ports_sha` input (a commit in main's history). A real
publish runs from this repository's main only. The packages this workflow
gained with the slim playground need yurt-ports#265 on main: python,
jupyter-kernel, python-seal, numpy's and pyzmq's skipped rebuild, and node's and
gemini-cli's `yurt_N` builds (published before it, they would go out as
`22.23.3-3` and `0.64.0-1`, which pkg ranks equal to a later `yurt_0`).
`python-dev` needs yurt-ports#275 (f4ff9bc), which added its port. Every
package publishes on its own: no image or playground release is involved, and
a sandbox picks up a new build with `pkg update` / `pkg upgrade`.

Several ordinary packages publish in one run with `package: list` and their
names in the `packages` input:

```sh
gh workflow run publish-package.yml -f package=list -f packages="jq xz zstd"
```

Each builds and is tested in a job of its own, in parallel. If one fails,
nothing is published; otherwise one commit publishes them all and one `Release`
signs them. `ports_sha`, `allow_new_build` and `allow_downgrade` hold for the
whole list. A list has 2 to 30 names, each once. `python-set`, `compiler-set`,
`reference-lapack` and `pkg` need a run of their own (`tools/publish_units.py`
says why). The order does not matter: a package builds the libraries it links
from yurt-ports at the same commit, not from another package's archive.
A long list needs a `ports_sha` that has yurt-ports#581: without it, every test
job checks the whole list and can reach its 120-minute limit.

Notes:

- **The Python set** (`python`, `numpy`, `pyzmq`, `jupyter-kernel`,
  `python-seal`, `python-dev`, `python-browser`) is the exception. `python`'s interpreter has
  NumPy's and pyzmq's C extensions linked in, the `numpy` and `pyzmq` packages
  hold only the Python files that go with them, `python-seal` (the
  playground's Suspend/Resume interpreter, with NumPy from `yurt_9` on and with
  pyzmq and ipykernel from `yurt_10` on) holds a copy of `python`'s standard
  library and of the Python files of `numpy`, `pyzmq` and `jupyter-kernel`,
  `python-dev` holds the headers and static libpython of `python`'s
  cpython build, for compiling extensions, and `python-browser` (from `yurt_11`
  on) is `python`'s interpreter built for browsers, which the playground puts in
  its place (needs guest SDK 0.0.62). So the seven publish together: the
  one `package: python-set` choice builds them in one run from one yurt-ports
  commit (the same `ports_sha`) and publishes all seven archives in one commit,
  with the one `yurt_N` build they share, which marks the set;
  none of them can be dispatched alone. The playground installs
  the newest build that all but `python-seal` and `python-dev` have, and a suspended notebook resumes only
  on the set it was suspended with. `python-dev` joined the set after the
  rest of 3.14.7 `yurt_0` was published (from yurt-ports b1760fa), so its
  first build comes from f4ff9bc. Nothing the cpython chain builds from
  changed between the two, and the shared `yurt_0` marks it as the same set.
  - The run builds the cpython chain once, with yurt-ports'
    `scripts/port-cache.sh`, cache off, in the order yurt-ports'
    `scripts/build-playground-image.sh` uses: zlib, bzip2, xz, OpenSSL,
    libzmq, SQLite, libffi (cpython's `_ctypes`), the interpreter the
    extensions compile against (`cpython-base`), pyzmq, numpy (which links
    the `reference-lapack` release `pins/reference-lapack.json` names; see
    below), the interpreter with them linked
    in (`cpython`), matplotlib with Pillow, contourpy and kiwisolver
    (`matplotlib`), the sealable interpreter, which has those, NumPy and pyzmq
    (`cpython-seal`), whose build fails if the kernel's checkpoint admission
    would refuse it, and `python`'s interpreter for browsers
    (`cpython-browser`). libffi needs yurt-ports#386 on the commit being built,
    and matplotlib yurt-ports#553.
  - It then packs the seven from those stages: `python` the interpreter,
    `numpy` and `pyzmq` their Python files (their stages are not rebuilt),
    `python-dev` the headers, `libpython3.14.a`,
    `config-3.14-wasm32-linux-musl` and pkg-config files of the cpython
    stage, `python-seal` the sealable interpreter with its standard library,
    NumPy, matplotlib, pyzmq and ipykernel, and `python-browser` the one for browsers
    (`cpython-browser`).
- `jupyter-kernel` fetches the pinned, public `jupyter-payload-v0.0.1`
  release of this repository; nothing is built.
- `pip` (`26.1.0`, pip 26.1 spelled as SemVer) takes pip from that same
  payload, plus the `pip`/`pip3` commands; nothing is built. `python`
  depends on it from the Python set's `yurt_1` on (yurt-ports#322), so
  publish `pip` before that set: a `pkg install python` cannot resolve
  without it.
- `node` stages a release of the private YurtOS/yurt-node, which its port
  fetches with `gh` using `PACKAGE_READ_TOKEN`. The node binary is the one the
  yurt-node release built, with the guest SDK named in its notes.
- `libffi` is `ffi.h`, `ffitarget.h`, a position-independent `libffi.a` and
  `libffi.pc` under `/usr`, what cffi builds against; `python-dev` depends on
  it from the Python set's `yurt_5` on (yurt-ports#391), so publish `libffi`
  before that set.
- `libjpeg-turbo` is the headers, a position-independent `libjpeg.a` and
  `libjpeg.pc` that pip compiles Pillow against, together with `zlib`.
- `yurt-sdk-libs` is the guest SDK's headers and libraries, which `clang` and
  `flang` use as their sysroot. A fix in them needs no new compilers, only a
  new `yurt-sdk-libs`; the next Python set needs a new `reference-lapack` and
  its pin only when a header changed, because LAPACK is compiled with the
  headers and links nothing (or when the releases cannot be compared, see
  below). `package: compiler-set` publishes the three in one commit, each
  tested with the other two; all three need a new version or build. Their
  first releases without their own copies (`clang` 23.1.7 `yurt_8`, `flang`
  23.1.3 `yurt_9`) must go this way, with `allow_new_build`.
  A `clang` up to `yurt_7` has the same files as `yurt-sdk-libs`: a user who has
  it removes that `clang` first.
- `reference-lapack` is the static Reference BLAS, CBLAS and LAPACK archives
  (with the Flang runtime they link) that NumPy links, built in Yurt from
  yurt-ports' `ports/reference-lapack` with the pinned Yurt CLI and image and
  the native Clang and Flang. Its build takes 32 to 47 minutes, so it is
  published on its own, and only when its result can change. The Python set
  refuses the pin when `ports/reference-lapack` changed since the pinned
  commit, or when a file its build reads differs between the `yurt-sdk-libs`,
  `clang` and `flang` releases of the two commits: the headers, `clang-23`,
  `llvm-ar`, Flang and their own libraries and modules, compared in the published
  archives (`READ` in `tools/reference_lapack_pin.py`). It also refuses what it
  cannot tell. LAPACK is built with the compiler ports of its commit, not with
  those archives, so for a compiler port that changed it compares the releases
  whose `ports_commit` has the port's tree at each of the two commits. A release
  from before `ports_commit` was recorded cannot be used for that. The
  Yurt CLI and image are not compared. The package records its commit in
  `usr/share/doc/reference-lapack/yurt-ports-commit`; the publish job refuses
  an archive that records another one, and the Python set refuses a pin whose
  `ports_sha` is not the recorded commit.
- `openssl-dev`, `curl-dev`, `mariadb-connector-c` and `libpq` are what pip
  compiles pycurl, mysqlclient and psycopg against. `curl-dev` and
  `mariadb-connector-c` depend on `openssl-dev` and `zlib`, and need `zlib`'s
  `yurt_2` or newer (position independent, yurt-ports#478). Publish `zlib`
  `yurt_2` (with `allow_new_build`) and `openssl-dev` before them.
- `rust` packs the pinned yurt-rust release of the Rust that runs inside Yurt
  (`rust-native-v…`): rustc, Cargo and std. Nothing is compiled. It depends on
  `clang`, so publish that first.
- `python-build-tools` packs the cmake, ninja and patchelf wheels of a release
  of the private YurtOS/yurt-pypi, which its port fetches with `gh` using
  `PACKAGE_READ_TOKEN`. `python-dev` depends on it, so publish it before the
  first Python set built from a yurt-ports commit with that dependency.
- `cmake` packs the program from the cmake wheel that `python-build-tools`
  pins, fetched the same way. Nothing is compiled.
- `libomp` is LLVM's OpenMP runtime: `libomp.a` for programs, `libomp.so` for
  extension modules, and `omp.h`. Publish it before a `clang` that links it for
  `-fopenmp`.
- `shadow` has `useradd`, `usermod`, `userdel`, `groupadd`, `groupmod`,
  `groupdel` and `nologin`, built without the suite's two GPL programs (`su`
  and `vipw`).
- `clang` depends on `yurt-wasm-postlink`, and both on `binaryen`. Publish
  `binaryen`, then `yurt-wasm-postlink`, before a `clang` that needs new versions
  of them: an unpinned `pkg install` passes over a release whose dependencies are
  not in the index and installs an older one, without saying why.
- `perl` cross-builds with perl-cross, which needs a Linux runner (it does).
- `tzdata`'s version is the IANA release as SemVer: 2026.6.0 is 2026f.
  `eudev` has `udevadm` and a static `libudev`, and no `udevd`.
- `sudo` is not offered: the image's `sudo` is what `sudo pkg install` runs
  under, and replacing it from a package is not a supported upgrade.

For local end-to-end loops, `yurt-repo-ci publish-local` is the CI stand-in. It
copies a built `.yurtpkg` into `artifacts/`, regenerates package metadata and
`index.json`, and writes placeholder bundles so `pkg --features test-fixtures`
can exercise the same repository layout for both `update` and `install`.
Those placeholders are never committed.

## Signing

`pkg` verifies `index.json` and every archive against a Sigstore bundle next to
it (`<file>.bundle`), offline, with the public-good trusted root the image
ships. Images pin the signer in `/etc/yurt-pkg/trusted-repos.toml`:

```toml
signing_subject = "https://github.com/YurtOS/yurt-packages/.github/workflows/release.yml@refs/heads/main"
signing_issuer  = "https://token.actions.githubusercontent.com"
```

Only `.github/workflows/release.yml` (`Release`), running on `main`, can produce
that identity. It signs keyless with the job's GitHub Actions OIDC token (a
Fulcio certificate and a Rekor log entry) through `cosign sign-blob --bundle`,
which writes a Sigstore bundle v0.3
(`application/vnd.dev.sigstore.bundle.v0.3+json`) with a message signature
over the raw file bytes, the format the `pkg` verifier reads.

Trust in that identity is trust in write access to `main`: `Release` signs
what `main` holds. `tools/repo_signing.py` limits that to releases nobody signed
before. It reads every commit, on any line of history, that holds a validly
signed `index.json` (so CI and `Release` check out the full history):

- the current index may not have a lower `index_version` than any of them;
- every release (name, version, build) any of them ever listed was signed. Its
  record must never change, its url must not move to another release (moving
  an archive means publishing a new build), its
  bundle must stay valid, and it is never signed again, even after it was
  dropped from the metadata and re-added;
- only releases no signed index ever listed may be unsigned ("pending"), and
  only those get signed.

History bundles are verified against the current trusted root. If Sigstore
retires a key from it, old bundles signed under that key stop verifying and drop
out of the history, together with the protection of releases that only they
listed. Any release a later signed index also listed keeps its protection.

That history is the anchor, so protect `main` against force-pushes and
deletion (a branch protection rule or ruleset that still lets
`github-actions[bot]` push): a force-pushed or orphan `main` drops the signed
history, and with it the rollback and re-sign protection for the next run.
Clients still refuse an `index_version` below the one they cached.

Each run:

1. plans, on the committed tree, which archives to sign: pending releases, and
   on the first run the legacy archives. Any check problem stops the run;
2. regenerates `index.json` from `packages/*.json`. Before that, it verifies the
   current `index.json` against its bundle with cosign; only before the first
   signed index may that bundle be the placeholder. The new index gets
   `index_version` above the anchor's, `generated_at` now, and `expires_at` 7
   days later. Clients accept an index until 30 days past `expires_at`, and
   never one whose `index_version` is not higher than the one they cached. It
   also writes each package's copy under `packages/by-hash/`, and the index
   names the copies;
3. signs the planned archives and `index.json`, and copies `index.json.bundle`
   to `index-bundles/<sha256 of index.json>.bundle`;
4. runs `tools/repo_signing.py check --strict --cosign cosign`, which runs
   `cosign verify-blob` with the pinned identity on every bundle. Only a
   cosign must be v3.0.6, and once per run it must verify the in-repo goreleaser
   fixture (`tests/fixtures/sigstore/`). That health check fetches the trusted
   root over TUF into a fresh per-run `TUF_ROOT`. Every later verify runs offline
   against that one `trusted_root.json` (`--trusted-root`). cosign exits 1 for
   every error, so after the health check an exit 1 can only be about the bundle,
   and it counts as invalid (a malformed bundle in history is skipped). A network
   failure can only fail the health check. These abort the run: a failed health
   check, no fetched `trusted_root.json`, a wrong version, a crash, a timeout or
   a missing binary;
5. drops the signed entries from `tools/legacy_placeholder_bundles.txt`,
   commits, and hands that one commit to the `push` job as a git bundle
   artifact. `sign` holds no write credential;
6. `push`, a second job, checks out `main` and verifies the hand-over: one
   commit on the commit `sign` started from (which must be in `main`'s
   history) that changes only `index.json`, `index.json.bundle`,
   `tools/legacy_placeholder_bundles.txt` and `artifacts/*.yurtpkg.bundle`
   (regular files; bundles added or changed, never deleted), and adds only
   copies of `packages/<name>.json` under `packages/by-hash/` and the new
   `index.json.bundle` under `index-bundles/`, named by the sha256 of the new
   `index.json`. It then fetches
   `main`: if another writer has changed the index, a bundle, `packages/`,
   `artifacts/` or the legacy list since `sign`'s checkout, it fails (the next
   run signs the new state). Otherwise it rebases and pushes with the writer
   app's token. Only the hand-over's tree is used: its message must be
   `chore: sign index.json (index_version N)`, and `push` makes the commit
   again as the bot.

It runs when a `Publish Package` run on `main` succeeds, by manual dispatch on
`main`, and weekly (Mondays 05:17 UTC). The weekly run renews `expires_at`:
every client rejects an index more than 37 days old. It has its own concurrency
group, `release`.

GitHub disables scheduled workflows in a public repository "when no repository
activity has occurred in 60 days"
([docs](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/disable-and-enable-workflows)).
The docs do not define activity or say whether the commits `Release` pushes
itself count, so don't rely on them. If the repository has been quiet, check
`gh workflow view release.yml` and run `gh workflow enable release.yml`. A
disabled schedule lets the index expire.

CI (`bundles` job) runs `tools/repo_signing.py check` with `cosign verify-blob`
on every pull request and push. Every committed bundle must be valid. The only
unsigned archives allowed are:

- pending releases, between a `Publish Package` commit and the `Release` run
  after it. A placeholder is never allowed;
- before the first signed index only, the 12 archives in
  `tools/legacy_placeholder_bundles.txt`. These were committed before `Release`
  existed, and each is pinned to its sha256. Once a signed index exists, the
  list must be empty. Never add an entry.

The check also requires every copy that a signed index named to stay unchanged: a
client may still hold that index. Never delete one, not even to remove a package:
for that, delete `packages/<name>.json` and the package's archives and bundles.
Until the next `Release` the old index still offers it, with a 404 archive. Never
publish a removed version again: its numbers would start over, and the mirror
keeps the old archives and refuses other bytes under their names.

Every bundle in `index-bundles/` must be the signature of the signed index it is
named after. One may be deleted once no client accepts its index (37 days).

A publish or a yank reaches clients only with the next `Release`. Nothing
starts one after a pull request, so dispatch `Release` once a yank has merged.
For a few minutes after a `Release`, caches can serve the new index with the
old `index.json.bundle`, or the reverse. A `pkg` that does not ask for the
hash-named signature then fails to update, and a later retry works.

The checker requires the Rekor v1 log entry (`hashedrekord` 0.0.1) that cosign
v3.0.6 writes on public-good today. If Sigstore moves signing to Rekor v2,
`Release` fails at its check: prove the new bundle against the `pkg` verifier
before relaxing it.

Setup: `Release` requests `contents: read` and `id-token: write` for its
`GITHUB_TOKEN`; the repository or the organization must allow workflows to
request `id-token: write`. `sign` runs third-party code (pip, setup-python,
cosign) and so has no environment and no write credential. Only `push` runs
in the `main-writer` environment and pushes with the writer app's token (see
[Writing to main](#writing-to-main)), minted in the step before the push and
given to the fetch and the push only. `push` runs nothing but git, shell and
three pinned actions (checkout, download-artifact, the token action): no
Python, no pip, no cosign and no code from this repository.
A push made with an app token triggers other workflows, so CI runs on
`Release` commits too.

A push to `main` that changes only `artifacts/`, `packages/`, `index-bundles/` and
the signed index runs only the tests that read them, plus the `bundles` job.
Everything else runs all tests, a re-run of such a push included.
`tools/ci_tests.py` decides, and names those tests.

## The mirror

`https://packages.yurtos.com` serves a copy of this repository from the Cloudflare
R2 bucket `yurt-packages`. GitHub stays the source: the mirror signs nothing, and
a client checks the same signatures on both.

`Mirror to R2` (`.github/workflows/mirror.yml`) runs `tools/r2_mirror.py` on the
current `main` after each successful `Release`, every day at 06:43 UTC, and by
manual dispatch on `main`. One run at a time. The script:

- lists the bucket (one request per 1000 files) and uploads only files that are
  missing or whose size or MD5 differs;
- uploads in this order: archives, their bundles, `packages/by-hash/`,
  `index-bundles/`, `packages/*.json`, `index.json.bundle`, and `index.json` last.
  So every file an index names is there before the index is;
- tries a short failure again, and stops at any other error;
- refuses to replace an `index.json` whose `index_version` is the same or higher.
  Each upload also succeeds only if the object is still the one that was listed;
- refuses to replace an archive or a hash-named file: browsers keep those for a
  year (`Cache-Control: public, max-age=31536000, immutable`). Everything else,
  archive bundles included, gets `no-cache`;
- deletes nothing. A file removed here stays on the mirror until the owner deletes
  it in the bucket. If it has to go, for example for its license, delete it there
  too.

The wheels that pip installs go there too ([Python wheels](#python-wheels)). `dist/`
is not mirrored.

**A half-updated index.** `index.json.bundle` and `index.json` are two uploads, so
for a moment (or until the next run, if the second one fails) the mirror has the new
signature with the old index. Nothing unsigned can get in. What a client sees:

- `pkg` built from yurt-pkg `960e07e` (2026-12-26) or later, and the playground,
  take the signature from `index-bundles/<sha256 of index.json>.bundle`. That file is
  uploaded before the index and never changes, so they are not affected.
- An older `pkg` reads `index.json.bundle`, and the signature does not match:
  `pkg update` fails, installs nothing, and works again after the second upload.

### Mirror setup

The owner does this once:

1. Create the bucket `yurt-packages`, connect `packages.yurtos.com` to it, and allow
   `GET` and `HEAD` from any origin in its CORS policy.
2. Create an R2 API token with "Object Read & Write" for this bucket only.
3. Under Settings > Environments, create `r2-mirror`, with deployment branches set
   to `main` only, and set these secrets in it: `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`
   and `R2_SECRET_ACCESS_KEY`. Keep no copy of them among the repository's secrets.
   Until all three are set, a run ends green with the notice "The mirror is not set
   up".
4. Dispatch `Mirror to R2` on `main`. The first run uploads everything (about
   2.8 GB). Then compare `https://packages.yurtos.com/index.json` with the one here.

The environment is what keeps the key on `main`: any branch's workflow can read a
repository secret, but not one in `r2-mirror`. The token's narrow scope limits what a
leaked key gives, and the signatures still protect clients.

### When a mirror run fails

Clients can still use GitHub, and the mirror keeps serving what it has. Nothing has
to be undone: run the workflow again, or wait for the daily run. It continues where
the failed one stopped. If it fails again, the last line of the log says why.
The packages go up before the wheels, so a failure in the wheel steps holds up only
the wheels: repair or delete the newest `wheelhouse-3.14-M` release. The reasons:

- `403` or `401`: the token is wrong, expired, or not for this bucket. Make a new
  one and set the two key secrets again.
- `has other bytes in the bucket`: someone changed an archive or a hash-named file.
  Find out which copy is right first. If it is the one here, delete the object in the
  bucket, purge its URL from Cloudflare's cache, and run again.
- `the mirror already has another index.json`: the bucket's index is as new as
  `main`'s or newer. This should not happen, so find out who wrote it. If `main` is
  right, delete `index.json` in the bucket and run again.
- `changed in the bucket during this run`: something else wrote to the bucket. Run
  again.
- `index.json.bundle is not the signature`, `is missing`, `is not a regular file`
  or `does not have the sha256`: `main` itself is damaged. Fix it here; `CI` should
  be failing too.

The index expires if the mirror stops being updated: clients reject one more than
37 days old. GitHub can disable the daily schedule of a quiet repository (see
[Signing](#signing)); check with `gh workflow view mirror.yml`.

## Python wheels

PyPI has no `linux_wasm32` wheels, so the python package's `/etc/pip.conf` names
`https://packages.yurtos.com/wheels/3.14/index.html` in `find-links`. R2 does not
serve `index.html` for a folder, so the address has the file name. The page links to
the wheels of the newest release `wheelhouse-3.14-M` in this repository, with their
sha256. A wheel is for a Python version, not for one build of the python package: a
new build uses the wheels already there. Install and use them on it before it is
published.

To publish, run the manual `Publish Wheelhouse` workflow on `main` with the tag
of a YurtOS/yurt-pypi release, whose gate installed and used each wheel. It checks
that release's archive against its manifest, creates the release of the same tag here
with the wheels as assets, and dispatches `Mirror to R2`, which writes the page
(`tools/wheelhouse.py`) and uploads the wheels before it. A tag that is already
released is refused: publish changed wheels as the next `M`. The build tools of a
yurt-pypi release (cmake, ninja, patchelf) are not published by it.

- `PACKAGE_READ_TOKEN` must also have Contents: read on yurt-pypi.
- If the release was made but the last step failed, dispatch `mirror.yml`.
- The Pythons published up to `yurt_12` read
  `https://yurtos.github.io/yurt-packages/wheels/yurt_N/`. `pages/` keeps those pages
  as they were on 2026-12-31. Delete it, and the step in `pages.yml` that copies it,
  when a train has shipped a newer Python.
- yurt-pypi is private, and this makes its wheels public. A wheel under the
  GPL needs its source published too.

## Rustup dist

This repository also serves the static dist server that stock `rustup` uses to
install the patched Yurt Rust toolchain (issue
[YurtOS/yurt-rust#66](https://github.com/YurtOS/yurt-rust/issues/66)).

- Component tarballs (`<package>-<X.Y.Z>-<target>.tar.gz`) are assets of the
  release `rustup-<X.Y.Z>-<date>` in this repository. They are never committed.
- Manifests are committed under `dist/` and served from GitHub Pages at
  `<pages root>/dist/`:

  ```text
  dist/channel-rust-<X.Y.Z>.toml(.sha256)            moving manifest for the channel
  dist/<date>/channel-rust-<X.Y.Z>.toml(.sha256)     immutable, pinnable as <X.Y.Z>-<date>
  dist/<date>/yurt-release-manifest.json             provenance, including tooling_sha
  ```

To publish, run the manual `Publish Rustup Dist` workflow with:

| Input | Meaning |
| --- | --- |
| `rust_release` | yurt-rust release tag, `rust-vX.Y.Z-A.B.C` |
| `tooling_ref` | yurt-rust ref with the emitter and checker (default `main`; independent of the release tag) |
| `date` | `YYYY-MM-DD`, empty means today (UTC) |
| `producer_host` | host whose archive supplies the guest `std` (default `x86_64-unknown-linux-gnu`) |

The workflow runs five jobs, each on a fresh VM, in the order
`plan → emit → publish → check → push`. The phases are in
`tools/publish_rustup_dist.sh` (`plan`, `emit`, `publish`, `push`), which does
only tokens, `gh`, `git` and process boundaries. Every rule (inputs, plan,
release manifest, packing, artifact validation, date rules) is in
`tools/rustup_dist_stage.py`.

| Job | What it does | Credential |
| --- | --- | --- |
| `plan` | validates the inputs, resolves an empty date to today (UTC) once, resolves `tooling_ref` to a commit SHA | `YURT_RUST_READ_TOKEN` |
| `emit` | runs the yurt-rust emitter at the planned SHA and uploads two artifacts: `rustup-dist` (one `dist.tar` with the five manifest files) and `rustup-components` (the tarballs) | `YURT_RUST_READ_TOKEN` |
| `publish` | validates both artifacts as data, rechecks eligibility on a fresh `main`, creates the release and uploads the components | the job's `GITHUB_TOKEN` (`contents: write`) |
| `check` | extracts `dist.tar` through the validator (only the five expected files), then runs the yurt-rust URL checker: every manifest URL must resolve to its declared sha256 | `YURT_RUST_READ_TOKEN` |
| `push` | verifies the digests from `publish`, then commits the five files onto a fresh `main` and pushes | the writer app's token, minted from the key in the `main-writer` environment |

Code from `tooling_ref` (the emitter and the checker) runs only in `emit` and
`check`, which hold only the read-only token. `publish` and `push` run only this
repository's scripts at the dispatched commit. They take every identity value
(version, revision, date, tag, producer host, tooling SHA) from `plan`, never
from an artifact.

A failed upload or check publishes no manifest. If the release
`rustup-<X.Y.Z>-<date>` exists and a manifest for that date is already
published, the run refuses. The date must also be strictly later than any
existing dated directory under `dist/`, so a same-day republish is not possible;
use a later date (dates in the future are rejected). The release stays a draft
until every component is uploaded and checked. A draft left over from a failed
run is replaced. A release that was published but has no manifest (a later job
failed) is refused, because a published release cannot change: dispatch again
with a later date. After a run dated today, that means waiting for the next UTC
day.

Runs are serialized with `Publish Package` by their shared `publish-package`
concurrency group. Replacing a left-over draft is safe only because of this
group. A run now holds the group longer, which can replace a pending
`Publish Package` run (a group keeps one pending run); if that happens, dispatch
that workflow again.

`push` never rebases. Each of its (at most three) attempts resets to a fresh
`main`, rechecks the date rules and stages exactly the five files. A publication
that lands in the meantime makes the run fail instead of being merged over.

**Reruns.** After any failure, dispatch a new full run. `publish` and `push`
refuse unless `github.run_attempt` is 1, so "Re-run failed jobs" fails in those
jobs. A rerun could otherwise skip validation or the URL check. A failed run can
leave a draft, a published release without manifests, or (if `push` timed out
after it landed) a published manifest. The next dispatch replaces the draft. For
the second it refuses: use a later date. For the third it refuses: check `main`.
Artifacts are kept for one day.

### Security model (what the isolation covers)

The five-job split keeps code from `tooling_ref` away from the writer app's
key and the push token minted from it, and the isolation contract covers this
workflow's use of them only. `push` is the only job of this workflow that runs
in the `main-writer` environment. `push` restores no cache, and it accepts only
the artifact whose digests `publish` computed.

It does **not** cover the other two jobs that run in `main-writer` and push
with the same app: `Release`'s `push` (see [Signing](#signing)), and
`publish-package.yml`'s `push`, which that workflow guards on its own:
- Tooling code in `emit` and `check` runs on the runner as the runner user.
  It can act with that job's Actions runtime token, and a dispatch on `main`
  writes cache entries scoped to `main`.
- `test-packages.yml` caches its host tools (key `test-packages`), which no
  other workflow reads.
- `publish-package.yml`'s `build` job restores and saves its own cache
  (`Swatinem/rust-cache`, key `publish-package-build`), with read-only
  credentials. Its `publish` job restores no cache and runs yurt-repo-ci from
  a yurt-pkg commit on main (built with `--locked`), with its crates. Only its
  `push` job runs in `main-writer`: it runs nothing but git and the pinned
  token action, and
  pushes only a commit it has verified to add the built archive and change
  `packages/<name>.json`. That file's content is yurt-repo-ci's output and is
  taken as is.

Also accepted: tooling code can reach the read-only `YURT_RUST_READ_TOKEN` in
the jobs it runs in.

### Setup and access

- `YURT_RUST_READ_TOKEN` (repository secret): a fine-grained PAT for
  `YurtOS/yurt-rust` only, with Contents: read. It is used for the tooling
  checkout, `gh release download` and the SHA lookup, by `plan`, `emit` and
  `check` only.
- The push uses the writer app and the `main-writer` environment, set up as in
  [Writing to main](#writing-to-main). An app token's push to `main` triggers
  `pages.yml`; a push made with the default `GITHUB_TOKEN` would not.
- Release creation and asset upload in `publish` use that job's `GITHUB_TOKEN`
  (`contents: write`), which expires with the job.
- First-dispatch checklist (needs the maintainer's go; nothing here has run on a
  hosted runner yet):
  - **First, before any dispatch:** under Settings > Environments, confirm that
    `main-writer` exists with deployment branches set to `main` only and holds
    the app's secrets, and that no repository secret of the same names
    remains. A dispatch creates a missing environment automatically, with no
    branch rule, and `push` would then read a repository secret, which a
    workflow on any branch can also read.
  - The organization may need to approve the fine-grained PAT.
  - The repository's or the organization's Actions settings may limit what
    `GITHUB_TOKEN` can do. If `publish` fails with a 403 on `release create`,
    check those settings. Confirm this at the first dispatch.
  - `YURT_RUST_READ_TOKEN` is a repository secret, so a workflow on any branch can
    read it. This is accepted: it is read-only, on the repository whose tooling
    the dispatcher already chooses.
  - Before dispatching, run the tooling smoke test locally against a
    `yurt-rust` checkout at the `tooling_ref` you will use:
    `YURT_RUST_TOOLING_DIR=<checkout> python3 -m unittest discover -s tests -p 'test_publish_workflow.py'`
    (needs PyYAML). It runs the real emitter and checker `--help`, and compares
    the emitter's `write_manifest` byte for byte with the validator's vendored
    `render_manifest`. CI cannot read `yurt-rust`, so there it skips.
  - Only a hosted run proves these: which secrets each job sees, the
    environment's branch gating, artifact transfer by id, the `run_attempt`
    refusal and the real Pages trigger.
- GitHub Pages must be enabled for this repository with source "GitHub Actions"
  before `pages.yml` can deploy. For the `YurtOS` organization and this
  repository the default Pages root, which is what users pass as `--dist-root`,
  is `https://yurtos.github.io/yurt-packages`. If the organization uses a custom
  Pages domain, the root is that domain plus `/yurt-packages` instead; confirm it
  under Settings > Pages.
- The acceptance workflow in `yurt-rust` uploads about 1 GB of artifacts per run
  (see its README).
- Privacy: yurt-rust is private, but publishing through stock rustup makes the
  patched toolchain binaries public release assets of `YurtOS/yurt-packages` and
  publishes yurt-rust's git SHA, release tag and asset names, sizes and hashes in
  `dist/<date>/yurt-release-manifest.json`; this was decided by hosting the dist
  under `yurt-packages`.
- Artifacts are public while they exist. This repository is public, so any
  signed-in GitHub user can download the artifacts that `emit` uploads (the
  re-split release archives, about 1 GB, kept for one day). This holds after a
  failed or unintended run too. Only dispatch for a release that is meant to be
  published.
- A missing or wrong writer app key is detected only in `push`, when it mints
  the token. By then `publish` has already published the release, so the next
  dispatch needs a later date.

Clients use `yurt-rustup-init.sh` from the `yurt-rust` repository. It reads its
pins file `scripts/rustup-init.pins` relative to its own location, so run it
from a `yurt-rust` checkout; do not `curl | bash` the script alone.

## Writing to main

Three jobs push to `main`: `Publish Package`'s `push`, `Release`'s `push` and
`Publish Rustup Dist`'s `push`. All three push as one identity, the GitHub App
`yurt-packages-writer`, whose key only `main`'s own workflow runs can read.
That identity is the only one allowed to bypass `main`'s ruleset, so a
workflow on another branch cannot push to `main`, even one that requests
`contents: write` for its own `GITHUB_TOKEN`.

Each of those jobs runs in the `main-writer` environment, mints an
installation token with `actions/create-github-app-token` (pinned by commit
SHA) in its next-to-last step, and passes it as `PUSH_TOKEN` to its last step,
the push, only. The action revokes the token when the job ends. Every
checkout keeps no credential, and no job's `GITHUB_TOKEN` can write to the
repository. A `Publish Package` dry run, which may run from any branch, uses
no environment and mints no token.

`tests/test_writer_app.py` checks this contract on all three workflows.

### Setup

1. The GitHub App `yurt-packages-writer`:
   - permissions: Contents read and write, Metadata read, and no others;
   - installed on `YurtOS/yurt-packages` only.
2. The environment `main-writer`, under Settings > Environments:
   - deployment branches: "Selected branches" with `main` only, and no tag
     rules;
   - no required reviewers, so publishing stays automatic;
   - secrets `WRITER_APP_CLIENT_ID` (the app's client ID, which is public)
     and `WRITER_APP_PRIVATE_KEY` (a private key of the app). No repository
     secret may have either name. The mint steps pass the client ID as
     `client-id`; the action's `app-id` input is deprecated, so no workflow
     reads a `WRITER_APP_ID` secret.
3. Once the workflows above have pushed with the app (one `Publish Package`
   dry run, one real publish and one `Release`), the ruleset on `main`
   (`POST /repos/YurtOS/yurt-packages/rulesets`), with the app (ID 6328030) as
   its only bypass actor:

   ```json
   {
     "name": "main: reviewed changes only",
     "target": "branch",
     "enforcement": "active",
     "conditions": { "ref_name": { "include": ["~DEFAULT_BRANCH"], "exclude": [] } },
     "bypass_actors": [
       { "actor_id": 6328030, "actor_type": "Integration", "bypass_mode": "always" }
     ],
     "rules": [
       { "type": "deletion" },
       { "type": "non_fast_forward" },
       {
         "type": "pull_request",
         "parameters": {
           "required_approving_review_count": 1,
           "dismiss_stale_reviews_on_push": true,
           "require_code_owner_review": false,
           "require_last_push_approval": true,
           "required_review_thread_resolution": true,
           "allowed_merge_methods": ["squash"]
         }
       },
       {
         "type": "required_status_checks",
         "parameters": {
           "strict_required_status_checks_policy": false,
           "required_status_checks": [
             { "context": "rustup-dist-publish" },
             { "context": "bundles" }
           ]
         }
       }
     ]
   }
   ```

   No role is a bypass actor, so the rules bind organization and repository
   admins too. The two checks are the jobs of `ci.yml`, which runs on pull
   requests. `require_last_push_approval` means whoever pushed last cannot
   approve the change, so one account alone cannot land one.
4. Then delete the repository secret `PACKAGE_PUBLISH_TOKEN`, the
   `rustup-publish` environment and its `RUSTUP_DIST_PUBLISH_TOKEN`, which
   these workflows no longer use.

## Licenses

The repository's own scripts, workflows, tests and metadata are licensed under
the Apache License, Version 2.0; see [LICENSE](LICENSE) and [NOTICE](NOTICE).

That license does not cover the packages. Each package keeps its upstream
license, named in the `license` field of the manifest inside its `.yurtpkg`
archive (for example, BusyBox is `GPL-2.0-only`).
