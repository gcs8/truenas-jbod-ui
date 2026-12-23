from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
PR_LABEL_WORKFLOW = ROOT / ".github" / "workflows" / "pr-labels.yml"


class BashCIContractTests(unittest.TestCase):
    def run_ci_routing_script(self, gh_responses: list[str]) -> tuple[subprocess.CompletedProcess[bytes], str, int, list[str]]:
        workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
        script = workflow["jobs"]["route"]["steps"][0]["run"]

        with tempfile.TemporaryDirectory() as raw_temp_dir:
            temp_dir = Path(raw_temp_dir)
            bin_dir = temp_dir / "bin"
            bin_dir.mkdir()
            output_path = temp_dir / "github-output"
            gh_state_path = temp_dir / "gh-state"
            sleep_calls_path = temp_dir / "sleep-calls"

            fake_gh = bin_dir / "gh"
            fake_gh.write_text(
                """#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

state_path = Path(os.environ["FAKE_GH_STATE"])
call_index = int(state_path.read_text(encoding="utf-8")) if state_path.exists() else 0
state_path.write_text(str(call_index + 1), encoding="utf-8")
responses = json.loads(os.environ["FAKE_GH_RESPONSES"])
response = responses[call_index]
if response == "error":
    sys.exit(1)
print(response)
""",
                encoding="utf-8",
            )
            fake_gh.chmod(0o755)

            fake_sleep = bin_dir / "sleep"
            fake_sleep.write_text(
                """#!/usr/bin/env python3
import os
from pathlib import Path
import sys

with Path(os.environ["FAKE_SLEEP_CALLS"]).open("a", encoding="utf-8") as handle:
    handle.write(sys.argv[1] + "\\n")
""",
                encoding="utf-8",
            )
            fake_sleep.chmod(0o755)

            env = os.environ.copy()
            env.update(
                {
                    "BRANCH_NAME": "fix/635-ci-routing-race",
                    "EVENT_NAME": "push",
                    "FAKE_GH_RESPONSES": json.dumps(gh_responses),
                    "FAKE_GH_STATE": str(gh_state_path),
                    "FAKE_SLEEP_CALLS": str(sleep_calls_path),
                    "GH_REPO": "example/project",
                    "GITHUB_OUTPUT": str(output_path),
                    "PATH": f"{bin_dir}{os.pathsep}{env['PATH']}",
                }
            )
            result = subprocess.run(
                ["bash"],
                cwd=ROOT,
                env=env,
                input=script.encode("utf-8"),
                capture_output=True,
                check=False,
            )
            output = output_path.read_text(encoding="utf-8")
            gh_calls = int(gh_state_path.read_text(encoding="utf-8"))
            sleep_calls = (
                sleep_calls_path.read_text(encoding="utf-8").splitlines()
                if sleep_calls_path.exists()
                else []
            )
            return result, output, gh_calls, sleep_calls

    def test_pr_label_workflow_uses_a_bash_safe_conventional_title_pattern(self) -> None:
        workflow = yaml.safe_load(PR_LABEL_WORKFLOW.read_text(encoding="utf-8"))
        script = workflow["jobs"]["label"]["steps"][0]["run"]

        self.assertIn("conventional_pattern=", script)
        self.assertIn('[[ "$title" =~ $conventional_pattern ]]', script)
        subprocess.run(["bash", "-n"], input=script.encode("utf-8"), check=True)

    def run_labeler(self, pulls: list[tuple[int, str, str]], events: dict[int, str]) -> tuple[int, list[str], set[int]]:
        """Run the labeler over (number, labels, title) rows as `gh --jq` prints them."""

        workflow = yaml.safe_load(PR_LABEL_WORKFLOW.read_text(encoding="utf-8"))
        script = workflow["jobs"]["label"]["steps"][0]["run"]
        with tempfile.TemporaryDirectory() as raw_temp_dir:
            root = Path(raw_temp_dir)
            fake_gh = root / "gh"
            fake_gh.write_text(
                """#!/usr/bin/env python3
import json, os, re, sys
state = json.loads(os.environ["FAKE_GH"])
path = next(arg for arg in sys.argv if arg.startswith("repos/"))
if "--method" in sys.argv:
    method = sys.argv[sys.argv.index("--method") + 1]
    label = next((arg.removeprefix("labels[]=") for arg in sys.argv if arg.startswith("labels[]=")), "")
    with open(os.environ["FAKE_GH_LOG"], "a", encoding="utf-8") as log:
        log.write(f"{method} {path} {label}".strip() + "\\n")
elif "/pulls?" in path:
    print("\\n".join(state["pulls"]))
else:
    number = re.search("/issues/([0-9]+)/events", path).group(1)
    with open(os.environ["FAKE_GH_LOG"], "a", encoding="utf-8") as log:
        log.write(f"EVENTS {number}\\n")
    if state["events"].get(number) == "error":
        sys.exit(1)
    print(state["events"].get(number, ""))
""",
                encoding="utf-8",
            )
            fake_gh.chmod(0o755)
            log = root / "log"
            log.touch()
            state = {
                "pulls": [f"{number}\t,{labels},\t{title}" for number, labels, title in pulls],
                "events": {str(number): text for number, text in events.items()},
            }
            result = subprocess.run(
                ["bash", "-e"], input=script.encode("utf-8"), capture_output=True, check=False, cwd=root,
                env={**os.environ, "PATH": f"{root}{os.pathsep}{os.environ['PATH']}", "GH_REPO": "o/r",
                     "FAKE_GH": json.dumps(state), "FAKE_GH_LOG": str(log)},
            )
            lines = log.read_text(encoding="utf-8").splitlines()
        self.assertNotIn(b"unbound variable", result.stderr)
        asked = {int(line.split()[1]) for line in lines if line.startswith("EVENTS")}
        return result.returncode, [line for line in lines if not line.startswith("EVENTS")], asked

    def test_the_labeler_labels_from_titles_and_leaves_hand_chosen_labels(self) -> None:
        early, late = "2026-12-01T00:00:00Z", "2026-12-02T00:00:00Z"
        code, writes, asked = self.run_labeler(
            [
                (1, "", "fix(ui): new"),
                (2, "bug", "fix: done"),
                (3, "bug", "feat: renamed after the label"),
                (4, "ci", "fix: a person chose ci"),
                (5, "", "fix: a person removed bug"),
                (6, "", "Title without a prefix"),
                (7, "", "wip: unknown type"),
                (8, "security,no-changelog", "[verified] docs(api)!: guide"),
                (9, "", "$(touch pwned) `id`: x"),
            ],
            {
                3: f"{early}\tlabel\n{late}\ttitle",
                4: f"{early}\ttitle\n{late}\tlabel",
                5: f"{late}\tlabel",
            },
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            writes,
            [
                "POST repos/o/r/issues/1/labels bug",
                "POST repos/o/r/issues/3/labels enhancement",
                "DELETE repos/o/r/issues/3/labels/bug",
                "POST repos/o/r/issues/8/labels documentation",
                "POST repos/o/r/issues/8/labels breaking",
            ],
        )
        self.assertEqual(asked, {1, 3, 4, 5, 8})

    def test_the_labeler_reports_a_failed_read_and_still_labels_the_rest(self) -> None:
        code, writes, _ = self.run_labeler([(1, "", "fix: unreadable"), (2, "", "fix: fine")], {1: "error"})

        self.assertEqual(code, 1)
        self.assertEqual(writes, ["POST repos/o/r/issues/2/labels bug"])

    def test_push_routing_rechecks_zero_and_defers_if_pull_request_appears(self) -> None:
        result, output, gh_calls, sleep_calls = self.run_ci_routing_script(["0", "1"])

        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8"))
        self.assertEqual(output, "run=false\n")
        self.assertEqual(gh_calls, 2)
        self.assertEqual(sleep_calls, ["15"])

    def test_push_routing_rechecks_zero_then_runs_if_still_zero(self) -> None:
        result, output, gh_calls, sleep_calls = self.run_ci_routing_script(["0", "0"])

        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8"))
        self.assertEqual(output, "run=true\n")
        self.assertEqual(gh_calls, 2)
        self.assertEqual(sleep_calls, ["15"])

    def test_push_routing_does_not_recheck_a_visible_pull_request(self) -> None:
        result, output, gh_calls, sleep_calls = self.run_ci_routing_script(["1"])

        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8"))
        self.assertEqual(output, "run=false\n")
        self.assertEqual(gh_calls, 1)
        self.assertEqual(sleep_calls, [])

    def test_push_routing_runs_full_ci_when_the_first_lookup_fails(self) -> None:
        result, output, gh_calls, sleep_calls = self.run_ci_routing_script(["error"])

        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8"))
        self.assertEqual(output, "run=true\n")
        self.assertEqual(gh_calls, 1)
        self.assertEqual(sleep_calls, [])

    def test_push_routing_runs_full_ci_when_the_recheck_fails(self) -> None:
        result, output, gh_calls, sleep_calls = self.run_ci_routing_script(["0", "error"])

        self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8"))
        self.assertEqual(output, "run=true\n")
        self.assertEqual(gh_calls, 2)
        self.assertEqual(sleep_calls, ["15"])


if __name__ == "__main__":
    unittest.main()
