"""The writer-app contract that every workflow pushing to main must keep.

Three jobs push to main: publish-package.yml `push`, release.yml `push` and
publish-rustup-dist.yml `push`. Each mints an installation token of the
yurt-packages-writer GitHub App, whose key is a secret of the `main-writer` environment
(deployment branches: main only), and the app is the only identity that may bypass main's
ruleset. `writer_violations` lists every way a workflow text breaks that contract:

- the app key secrets are read by one step only, the mint step, with exactly the agreed inputs;
- the minted token reaches one step only, the job's last step, as its PUSH_TOKEN, and the
  mint step comes right before it;
- the environment is set on the pushing job only;
- the retired push tokens, their environment and the app-ID input are not referenced at all.

Not a test module (no test_ prefix): the workflow tests import it.
"""

from __future__ import annotations

import re

import yaml

MINT_ACTION = "actions/create-github-app-token"
MINT_ID = "writer"
MINT_WITH = {
    "client-id": "${{ secrets.WRITER_APP_CLIENT_ID }}",
    "private-key": "${{ secrets.WRITER_APP_PRIVATE_KEY }}",
    "repositories": "yurt-packages",
    "permission-contents": "write",
}
WRITER_SECRETS = ("WRITER_APP_CLIENT_ID", "WRITER_APP_PRIVATE_KEY")
TOKEN = "${{ steps.writer.outputs.token }}"
ENVIRONMENT = "main-writer"
# WRITER_APP_ID: the action's app-id input is deprecated; the mint step takes the client ID.
RETIRED = ("PACKAGE_PUBLISH_TOKEN", "RUSTUP_DIST_PUBLISH_TOKEN", "rustup-publish", "WRITER_APP_ID", "app-id:")
PINNED = re.compile(r"^actions/create-github-app-token@[0-9a-f]{40}$")

EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.S)
# Context names are case-insensitive in expressions.
SECRETS_REF = re.compile(r"(?<![\w.$-])secrets\b\s*(\.\s*([A-Za-z_][A-Za-z0-9_-]*))?", re.I)
STEPS_REF = re.compile(r"(?<![\w.$-])steps\b\s*(\.\s*([A-Za-z_][A-Za-z0-9_-]*))?", re.I)


def strip_comments(text: str) -> str:
    return "\n".join(re.sub(r"(^|\s)#.*$", "", line) for line in text.splitlines())


def _refs(pattern: re.Pattern, text: str) -> list[str | None]:
    """The member each reference of a context reads (None: not a plain `context.NAME`)."""
    found = []
    for expression in EXPRESSION.findall(text):
        for match in pattern.finditer(expression):
            found.append(match.group(2))
    return found


def _strings(node):
    if isinstance(node, dict):
        for key, value in node.items():
            if isinstance(key, str):
                yield key
            yield from _strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _strings(value)
    elif isinstance(node, str):
        yield node


def _node_text(node) -> str:
    """Every string of a parsed node, joined; `if:` values count as expressions too."""
    parts = []
    for value in _strings(node):
        parts.append(value)
    if isinstance(node, dict) and isinstance(node.get("if"), str) and "${{" not in node["if"]:
        parts.append("${{ " + node["if"] + " }}")
    return "\n".join(parts)


def environment_name(job: dict):
    environment = job.get("environment")
    if isinstance(environment, dict):
        environment = environment.get("name")
    return environment


def writer_violations(text: str, job_name: str, push_step: str, environment: str) -> list[str]:
    """Every way `text` (a workflow) breaks the writer-app contract for its pushing job.

    `push_step` is the name of the step that pushes; `environment` is the exact `environment:`
    value the pushing job must carry."""
    bad: list[str] = []
    raw = strip_comments(text)
    for retired in RETIRED:
        if retired in text:
            bad.append(f"{retired} is referenced")

    # Raw scan: sees what a parse folds away (anchors, merge keys).
    secret_refs = _refs(SECRETS_REF, raw)
    for name in WRITER_SECRETS:
        if secret_refs.count(name) != 1:
            bad.append(f"raw: secrets.{name} must appear exactly once")
    if any(name is None for name in secret_refs):
        bad.append("raw: secrets used other than as secrets.NAME")
    step_refs = _refs(STEPS_REF, raw)
    if any(name is None for name in step_refs):
        bad.append("raw: steps used other than as steps.ID")
    if [name.lower() for name in step_refs if name].count(MINT_ID) != 1:
        bad.append(f"raw: steps.{MINT_ID} must appear exactly once")
    if raw.count("writer.outputs") != 1:
        bad.append("raw: the writer token must appear exactly once")

    wf = yaml.safe_load(text)
    jobs = wf.get("jobs") or {}
    outside = {key: value for key, value in wf.items() if key != "jobs"}
    outside_text = _node_text(outside)
    if _refs(SECRETS_REF, outside_text) or _refs(STEPS_REF, outside_text):
        bad.append("a secret or step reference outside jobs")

    for name, job in jobs.items():
        if name != job_name:
            if environment_name(job) is not None:
                bad.append(f"{name}: has an environment")
            if ENVIRONMENT in yaml.safe_dump(job):
                bad.append(f"{name}: names {ENVIRONMENT}")
            if MINT_ACTION in yaml.safe_dump(job):
                bad.append(f"{name}: uses {MINT_ACTION}")
            job_text = _node_text(job)
            if set(_refs(SECRETS_REF, job_text)) & set(WRITER_SECRETS):
                bad.append(f"{name}: reads the writer key")

    job = jobs.get(job_name)
    if not isinstance(job, dict):
        return bad + [f"job {job_name} is missing"]
    if job.get("environment") != environment:
        bad.append(f"{job_name}: environment is {job.get('environment')!r}, not {environment!r}")
    if (job.get("permissions") or {}).get("contents") != "read":
        bad.append(f"{job_name}: the job token must stay contents: read")
    job_level = {key: value for key, value in job.items() if key != "steps"}
    if set(_refs(SECRETS_REF, _node_text(job_level))) & set(WRITER_SECRETS) or _refs(STEPS_REF, _node_text(job_level)):
        bad.append(f"{job_name}: the writer key or token outside its steps")

    steps = job.get("steps") or []
    mints = [i for i, step in enumerate(steps) if str(step.get("uses", "")).split("@", 1)[0] == MINT_ACTION]
    pushes = [i for i, step in enumerate(steps) if step.get("name") == push_step]
    if len(mints) != 1 or len(pushes) != 1:
        return bad + [f"{job_name}: needs one mint step and one {push_step!r} step"]
    mint, push = steps[mints[0]], steps[pushes[0]]
    if pushes[0] != len(steps) - 1 or mints[0] != pushes[0] - 1:
        bad.append(f"{job_name}: the mint step must come right before {push_step!r}, the last step")
    if not PINNED.match(mint.get("uses", "")):
        bad.append("the mint action is not pinned by commit SHA")
    if mint.get("id") != MINT_ID:
        bad.append(f"the mint step's id is not {MINT_ID}")
    if mint.get("with") != MINT_WITH:
        bad.append(f"the mint step's inputs are {mint.get('with')!r}")
    if set(mint) - {"name", "id", "if", "uses", "with"}:
        bad.append(f"the mint step has extra keys {sorted(set(mint) - {'name', 'id', 'if', 'uses', 'with'})}")
    if mint.get("if") != push.get("if"):
        bad.append("the mint step and the push step run under different conditions")
    if (push.get("env") or {}).get("PUSH_TOKEN") != TOKEN:
        bad.append(f"{push_step!r}: PUSH_TOKEN is not the writer token")
    push_text = _node_text({key: value for key, value in push.items() if key != "env"})
    if _refs(SECRETS_REF, push_text) or _refs(STEPS_REF, push_text):
        bad.append(f"{push_step!r}: reads a secret or step output outside its env")
    run = push.get("run", "")
    for leak in ("GITHUB_ENV", "GITHUB_OUTPUT", "GITHUB_STATE", "set -x", "set -euxo"):
        if leak in run:
            bad.append(f"{push_step!r}: {leak} could carry or print the token")
    for i, step in enumerate(steps):
        if i in (mints[0], pushes[0]):
            continue
        step_text = _node_text(step)
        if set(_refs(SECRETS_REF, step_text)) & set(WRITER_SECRETS):
            bad.append(f"{job_name}: step {step.get('name')!r} reads the writer key")
        if MINT_ID in [(ref or "").lower() for ref in _refs(STEPS_REF, step_text)]:
            bad.append(f"{job_name}: step {step.get('name')!r} reads the writer token")
    return bad
