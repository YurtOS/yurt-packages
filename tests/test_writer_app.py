"""Every workflow that pushes to main does so with the writer app's token, and only from the
main-writer environment (see support_writer.py for the contract).

Each workflow is checked as it is, then with mutations that each break the contract in one way;
every mutation must be caught.
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

try:
    import yaml
except ImportError as error:  # fail loudly: the workflow tests must never be skipped
    raise ImportError("PyYAML is required for the workflow tests: pip install pyyaml==6.0.2") from error

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support_writer import writer_violations  # noqa: E402

WORKFLOWS = Path(__file__).resolve().parent.parent / ".github" / "workflows"

# workflow file -> (pushing job, push step, the job's exact environment value)
PUSHERS = {
    # A dry run, allowed from any branch, uses no environment: the main-only rule would refuse it.
    "publish-package.yml": ("push", "Push to main", "${{ !inputs.dry_run && 'main-writer' || '' }}"),
    "release.yml": ("push", "Push to main", "main-writer"),
    "publish-rustup-dist.yml": ("push", "Commit and push the manifests", "main-writer"),
}

MINT_HEAD = "        id: writer\n"
CLIENT_ID = "          client-id: ${{ secrets.WRITER_APP_CLIENT_ID }}\n"
KEY = "          private-key: ${{ secrets.WRITER_APP_PRIVATE_KEY }}\n"
CONTENTS = "          permission-contents: write\n"
TOKEN = "PUSH_TOKEN: ${{ steps.writer.outputs.token }}\n"
# The first line of each push step's script, and a line before it that hands the token on.
RUN_HEAD = {
    "publish-package.yml": "          set -euo pipefail\n          start=",
    "release.yml": "          start=\"$(cat \"$RUNNER_TEMP/release-start\")\"\n          # The token goes",
    "publish-rustup-dist.yml": "          \"$GITHUB_WORKSPACE/trusted/tools/publish_rustup_dist.sh\" push\n",
}
LEAK = '          echo "T=$PUSH_TOKEN" >> "$GITHUB_ENV"\n'


def mutations(name: str) -> dict[str, list[tuple[str, str]]]:
    """label -> (old, new) replacements of the first occurrence, for the workflow `name`."""
    job, _, environment = PUSHERS[name]
    found = {
        "the key read by a second step": [(TOKEN, TOKEN + "          KEY: ${{ secrets.WRITER_APP_PRIVATE_KEY }}\n")],
        "the key under another name": [(KEY, "          private-key: ${{ secrets.OTHER_KEY }}\n")],
        "toJSON(secrets) in the push step": [(TOKEN, TOKEN + "          ALL: ${{ toJSON(secrets) }}\n")],
        "secrets['X'] in the push step": [(TOKEN, TOKEN + "          K: ${{ secrets['WRITER_APP_PRIVATE_KEY'] }}\n")],
        "an extra token permission": [(CONTENTS, CONTENTS + "          permission-workflows: write\n")],
        "the token for every repository": [("          repositories: yurt-packages\n", "")],
        "read-only token": [(CONTENTS, "          permission-contents: read\n")],
        "the mint step by tag": [("create-github-app-token@acaece7d8da19e4b5d04e168913c70a76932682e", "create-github-app-token@v3")],
        "the mint step's id renamed": [(MINT_HEAD, "        id: app\n"), ("steps.writer.outputs", "steps.app.outputs")],
        "the token in the job env": [(f"\n  {job}:\n", f"\n  {job}:\n    env:\n      T: ${{{{ steps.writer.outputs.token }}}}\n")],
        "the token read twice": [(TOKEN, TOKEN + "          AGAIN: ${{ steps.writer.outputs.token }}\n")],
        "toJSON(steps) in the push step": [(TOKEN, TOKEN + "          ALL: ${{ toJSON(steps) }}\n")],
        "the token written to GITHUB_ENV": [(RUN_HEAD[name], LEAK + RUN_HEAD[name])],
        "no environment": [(f"    environment: {environment}\n", "")],
        "the retired package token": [(TOKEN, "PUSH_TOKEN: ${{ secrets.PACKAGE_PUBLISH_TOKEN }}\n")],
        "the retired rustup token": [(TOKEN, "PUSH_TOKEN: ${{ secrets.RUSTUP_DIST_PUBLISH_TOKEN }}\n")],
        "the deprecated app-id input": [(CLIENT_ID, "          app-id: ${{ secrets.WRITER_APP_ID }}\n")],
        "the client id under another name": [(CLIENT_ID, "          client-id: ${{ secrets.OTHER_ID }}\n")],
        "the job token can write": [(f"    environment: {environment}\n    permissions:\n      contents: read\n", f"    environment: {environment}\n    permissions:\n      contents: write\n")],
    }
    if name == "publish-package.yml":
        found["the mint step runs on a dry run"] = [("        id: writer\n        if: ${{ !inputs.dry_run }}\n", "        id: writer\n")]
        found["an environment on the build job"] = [("\n  build:\n", "\n  build:\n    environment: main-writer\n")]
        found["main-writer on dry runs too"] = [(f"    environment: {environment}\n", "    environment: main-writer\n")]
        # The read-token step: its own secret.
        found["the client id read by the build job"] = [
            ("secrets.PACKAGE_READ_TOKEN", "secrets.WRITER_APP_CLIENT_ID"),
        ]
    if name == "release.yml":
        # The sign job runs third-party code (pip, setup-python, cosign): it must never hold
        # the key or the token, nor run in the environment.
        found["an environment on the sign job"] = [("\n  sign:\n", "\n  sign:\n    environment: main-writer\n")]
        found["the key read by the sign job"] = [
            ("      - name: Sign index.json\n", "      - name: Sign index.json\n        env:\n          K: ${{ secrets.WRITER_APP_PRIVATE_KEY }}\n"),
        ]
        found["the token read by a signing step"] = [
            ("      - name: Sign index.json\n", "      - name: Sign index.json\n        env:\n          T: ${{ steps.writer.outputs.token }}\n"),
        ]
    if name == "publish-rustup-dist.yml":
        found["an environment on the publish job"] = [("\n  publish:\n", "\n  publish:\n    environment: main-writer\n")]
        found["the retired environment"] = [(f"    environment: {environment}\n", "    environment: rustup-publish\n")]
    return found


class WriterAppTest(unittest.TestCase):
    def test_every_pushing_workflow_keeps_the_contract(self) -> None:
        for name, (job, step, environment) in PUSHERS.items():
            with self.subTest(workflow=name):
                text = (WORKFLOWS / name).read_text(encoding="utf-8")
                self.assertEqual(writer_violations(text, job, step, environment), [])

    def test_no_other_workflow_reads_the_writer_key_or_names_its_environment(self) -> None:
        for path in sorted(WORKFLOWS.glob("*.yml")):
            if path.name in PUSHERS:
                continue
            with self.subTest(workflow=path.name):
                text = path.read_text(encoding="utf-8")
                for word in ["WRITER_APP", "main-writer", "create-github-app-token", "PACKAGE_PUBLISH_TOKEN", "RUSTUP_DIST_PUBLISH_TOKEN", "rustup-publish"]:
                    self.assertNotIn(word, text)

    def test_every_break_of_the_contract_is_caught(self) -> None:
        for name, (job, step, environment) in PUSHERS.items():
            source = (WORKFLOWS / name).read_text(encoding="utf-8")
            for label, replacements in mutations(name).items():
                with self.subTest(workflow=name, mutation=label):
                    text = source
                    for old, new in replacements:
                        self.assertIn(old, text, "mutation anchor not found")
                        text = text.replace(old, new, 1)
                    yaml.safe_load(text)  # still a valid YAML document
                    self.assertNotEqual(writer_violations(text, job, step, environment), [])


if __name__ == "__main__":
    unittest.main()
