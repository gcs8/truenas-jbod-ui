from __future__ import annotations

import ast
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import yaml


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_DIR = ROOT / ".github" / "workflows"
CI_WORKFLOW = WORKFLOW_DIR / "ci.yml"
PUBLISH_GHCR_WORKFLOW = WORKFLOW_DIR / "publish-ghcr.yml"
PUBLISH_PUBLIC_DEMO_WORKFLOW = WORKFLOW_DIR / "publish-public-demo.yml"
PUBLIC_DOCS_LINKS_WORKFLOW = WORKFLOW_DIR / "public-docs-links.yml"
CAPTURE_SCREENSHOTS_WORKFLOW = WORKFLOW_DIR / "capture-public-demo-screenshots.yml"
RELEASE_CHECKLIST = ROOT / "docs" / "RELEASE_CHECKLIST.md"
PUBLIC_DEMO_SPEC = ROOT / "qa" / "public-demo.spec.js"
ADMIN_CLEANROOM_CONFIG = ROOT / "qa" / "fixtures" / "admin-cleanroom-config.yaml"
ADMIN_CLEANROOM_SPEC = ROOT / "qa" / "admin-operations.spec.js"
LIVE_UI_SPEC = ROOT / "qa" / "ui-switching.spec.js"
LIVE_ESXI_SPEC = ROOT / "qa" / "esxi-smoke.spec.js"
SMOKE_CONFIG = ROOT / "tests" / "fixtures" / "ci-smoke-config.yaml"
SMOKE_COMPOSE = ROOT / "tests" / "fixtures" / "ci-smoke.compose.yml"
EXTERNAL_ACTION_RE = re.compile(
    r"^\s*uses:\s*(?P<action>[^@\s#]+)@(?P<ref>[^\s#]+)(?:\s+#\s*(?P<version>v\d+))?\s*$",
    re.MULTILINE,
)


class CIWorkflowContractTests(unittest.TestCase):
    def test_release_fixture_job_runs_the_checked_matrix_without_a_timing_gate(self):
        path = WORKFLOW_DIR / "release-fixtures.yml"
        self.assertTrue(path.is_file(), "no fixture QA job")
        workflow = yaml.safe_load(self.read(path))
        triggers = workflow.get("on", workflow.get(True))
        self.assertEqual(set(triggers), {"pull_request", "schedule", "workflow_dispatch"})
        self.assertEqual(triggers["pull_request"]["branches"], ["main"])
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        job = workflow["jobs"]["release-fixtures"]
        self.assertEqual(job["runs-on"], "ubuntu-latest")
        self.assertEqual(job["timeout-minutes"], 25)
        self.assertNotIn("secrets.", self.read(path))
        self.assertNotIn("continue-on-error", job)
        self.assertFalse(any(step.get("continue-on-error") for step in job["steps"]))
        step = job["steps"][-1]["run"]
        self.assertIn("set -euo pipefail", step)
        self.assertIn("scripts/run_compose_runtime_matrix.py", step)
        self.assertIn("--release-fixture-checks", step)
        self.assertIn("--config-fixture tests/fixtures/ci-smoke-config.yaml", step)
        self.assertNotIn("|| true", step)
        self.assertEqual(job["if"], "github.event_name == 'workflow_dispatch' || "
                         "(github.event_name == 'schedule' && github.ref == 'refs/heads/main') || "
                         "(github.event_name == 'pull_request' && github.event.pull_request.head.repo.full_name == github.repository)")

    def test_fixture_job_rejects_missing_matrix_assertion_or_failed_child(self):
        from scripts.run_compose_runtime_matrix import SUCCESS_MARKER

        path = WORKFLOW_DIR / "release-fixtures.yml"
        step = yaml.safe_load(self.read(path))["jobs"]["release-fixtures"]["steps"][-1]["run"]
        fixture_marker = "release_fixture_checks=ok offline_browser=pass app_perf=pass history_perf=pass"
        with tempfile.TemporaryDirectory() as temp:
            scratch = Path(temp)
            (scratch / "iid").write_text("sha256:" + "a" * 64)
            child = scratch / "python3"
            child.write_text('#!/bin/sh\nprintf "%s\\n" "$FAKE_OUTPUT"\nexit "$FAKE_STATUS"\n')
            child.chmod(0o700)
            for output, status, passes in (
                (SUCCESS_MARKER + "\n" + fixture_marker, 0, True),
                (SUCCESS_MARKER, 0, False), (fixture_marker, 0, False),
                (SUCCESS_MARKER + "\n" + fixture_marker, 1, False),
            ):
                with self.subTest(output=output, status=status):
                    result = subprocess.run(["bash", "-c", step], cwd=ROOT, capture_output=True,
                                            env={"QA_SCRATCH": temp, "PATH": temp + os.pathsep + os.defpath,
                                                 "FAKE_OUTPUT": output, "FAKE_STATUS": str(status)}, timeout=10)
                    self.assertEqual(result.returncode == 0, passes, result.stderr)
            failed_output = "\n".join((
                "truenas-jbod-ui  | 2027-01-01 https://private.example.test docker log line",
                "fixture_browser_failure: qa/private-restore.spec.js:25 synthetic failing test",
                "scripts.run_private_qa_restore.QaRestoreError: command failed with exit code 1",
            ))
            result = subprocess.run(["bash", "-c", step], cwd=ROOT, capture_output=True, text=True,
                                    env={"QA_SCRATCH": temp, "PATH": temp + os.pathsep + os.defpath,
                                         "FAKE_OUTPUT": failed_output, "FAKE_STATUS": "1"}, timeout=10)
            self.assertEqual(result.returncode, 1)
            self.assertIn("fixture_browser_failure: qa/private-restore.spec.js:25 synthetic failing test", result.stderr)
            self.assertNotIn("private.example.test", result.stderr)

    def test_published_scan_is_main_only_serial_and_least_privilege(self) -> None:
        path = WORKFLOW_DIR / "published-image-scan.yml"
        self.assertTrue(path.is_file(), "published image scan workflow is missing")
        text = self.read(path)
        workflow = yaml.safe_load(text)
        triggers = workflow.get("on", workflow.get(True, {}))
        self.assertEqual(set(triggers), {"pull_request", "schedule", "workflow_dispatch"})
        self.assertEqual(triggers["pull_request"]["branches"], ["main"])
        self.assertEqual(triggers["schedule"], [{"cron": "41 5 * * *"}])
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        jobs = workflow["jobs"]
        self.assertEqual(set(jobs), {"test", "scan"})
        self.assertNotIn("permissions", jobs["test"])
        writer = jobs["scan"]
        self.assertEqual(writer["permissions"], {"contents": "read", "packages": "read", "issues": "write"})
        self.assertEqual(writer["if"], "github.ref == 'refs/heads/main' && (github.event_name == 'schedule' || github.event_name == 'workflow_dispatch')")
        self.assertEqual(writer["needs"], ["test"])
        self.assertEqual(writer["concurrency"], {"group": "published-image-scan-writer", "cancel-in-progress": False})
        for job in jobs.values():
            self.assertEqual(job["runs-on"], "ubuntu-latest")
            self.assertNotIn("runner.", json.dumps(job.get("env", {})))
            self.assertNotIn("services", job)
            for step in job["steps"]:
                self.assertNotIn("continue-on-error", step)
        steps = writer["steps"]
        token_steps = [step for step in steps if "github.token" in json.dumps(step.get("env", {}))]
        self.assertEqual(token_steps, [steps[-1]])
        self.assertEqual(steps[-1]["env"]["GITHUB_TOKEN"], "${{ github.token }}")
        self.assertIn("sync", steps[-1]["run"])
        self.assertIn("scan", steps[-2]["run"])
        self.assertIn("test_published_image_scan.py", json.dumps(jobs["test"]))
        for forbidden in ("secrets.", "packages: write", "pull_request_target", "upload-artifact", "docker build"):
            self.assertNotIn(forbidden, text)
        ci_actions = {step["uses"] for job in yaml.safe_load(self.read(CI_WORKFLOW))["jobs"].values()
                      for step in job.get("steps", []) if "uses" in step}
        for job in jobs.values():
            for step in job["steps"]:
                if "uses" in step:
                    self.assertIn(step["uses"], ci_actions)

    def test_published_scan_native_policy_and_verified_version_pin(self) -> None:
        policy = ROOT / ".trivyignore.yaml"
        self.assertTrue(policy.is_file(), "native ignore policy is missing")
        script = ROOT / ".github/scripts/published_image_scan.py"
        spec = importlib.util.spec_from_file_location("published_image_scan_policy", script)
        assert spec is not None and spec.loader is not None
        scanner = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(scanner)
        validated = scanner.validate_policy(self.read(policy))
        self.assertEqual(validated["secrets"], [])
        source = self.read(script)
        self.assertIn('TRIVY_VERSION = "0.76.2"', source)
        self.assertIn("bc0fc726e017b8927a62b2d3531d7a84ee01769daf5c99ed866dced54089fdbf", source)
        self.assertIn("802e4ac1418ed967cd3c4b901f4f71ca00b7363ede67778665a22d9f13f58c83", source)
        self.assertTrue((ROOT / ".github/PUBLISHED_IMAGE_SCAN.md").is_file())

    def test_published_scan_policy_contract_accepts_reviewed_exceptions_only(self) -> None:
        policy = ROOT / ".trivyignore.yaml"
        future = (datetime.now(timezone.utc).date() + timedelta(days=30)).isoformat()
        valid = (
            "vulnerabilities:\n  - id: CVE-2000-0001\n"
            f"    statement: Synthetic reviewed exception\n    expired_at: {future}\nsecrets: []\n"
        )
        original_read = self.read
        for text in ("vulnerabilities: []\nsecrets: []\n", valid):
            with self.subTest(valid=text), patch.object(
                self, "read", side_effect=lambda path: text if path == policy else original_read(path)
            ):
                self.test_published_scan_native_policy_and_verified_version_pin()
        invalid = (
            valid.replace("Synthetic reviewed exception", "' '"),
            valid.replace(future, "2000-01-01"),
            valid.replace("secrets: []", "secrets: [{id: synthetic-secret}]"),
            valid + "secrets: []\n",
        )
        for text in invalid:
            with self.subTest(invalid=text), patch.object(
                self, "read", side_effect=lambda path: text if path == policy else original_read(path)
            ), self.assertRaises(ValueError):
                self.test_published_scan_native_policy_and_verified_version_pin()

    def test_workflow_lint_covers_all_workflows_and_its_own_inputs(self) -> None:
        path = WORKFLOW_DIR / "workflow-lint.yml"
        self.assertTrue(path.is_file(), "the maintained workflow lint workflow is missing")
        text = self.read(path)
        workflow = yaml.safe_load(text)
        triggers = workflow.get("on", workflow.get(True, {}))
        self.assertEqual(set(triggers), {"pull_request", "push", "workflow_dispatch"})
        for event in ("pull_request", "push"):
            self.assertEqual(triggers[event]["branches"], ["main"])
            self.assertEqual(triggers[event]["paths"], [".github/**", "tests/test_ci_contract.py"])
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        self.assertEqual(set(workflow["jobs"]), {"lint"})
        job = workflow["jobs"]["lint"]
        self.assertEqual(job["runs-on"], "ubuntu-latest")
        self.assertEqual(job["timeout-minutes"], 10)
        for key in ("permissions", "container", "services", "continue-on-error", "if", "env"):
            self.assertNotIn(key, job)
        steps = job["steps"]
        actions = [step["uses"] for step in steps if "uses" in step]
        self.assertEqual(actions, [
            "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1",
            "actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0",
        ])
        self.assertFalse(steps[0]["with"]["persist-credentials"])
        self.assertEqual(steps[1]["with"]["python-version"], "3.12")
        for step in steps:
            for key in ("continue-on-error", "if", "env"):
                self.assertNotIn(key, step)
        self.assertEqual([step["run"] for step in steps if "run" in step], [
            "python -m unittest discover -s .github/tests -p 'test_workflow_lint.py' -v",
            'python .github/scripts/workflow_lint.py --install-tools "$RUNNER_TEMP/workflow-lint-tools"',
            'python .github/scripts/workflow_lint.py --tools-dir "$RUNNER_TEMP/workflow-lint-tools" '
            '--report-dir "$RUNNER_TEMP/workflow-lint-reports"',
        ])
        for forbidden in ("secrets.", "github.token", "pip install", "npx", "curl", "-shellcheck="):
            self.assertNotIn(forbidden, text)
        config = yaml.safe_load(self.read(ROOT / ".github/actionlint.yaml"))
        self.assertEqual(config, {"self-hosted-runner": {"labels": ["jbod-native-trial", "ubuntu-26.04"]}})

    def test_dependency_audits_cover_inputs_policy_and_weekly_schedule(self) -> None:
        workflow = yaml.safe_load(self.read(WORKFLOW_DIR / "dependency-audit.yml"))
        triggers = workflow.get("on", workflow.get(True, {}))
        self.assertEqual(set(triggers), {"pull_request", "schedule", "workflow_dispatch"})
        self.assertEqual(triggers["pull_request"]["branches"], ["main"])
        self.assertEqual(set(triggers["pull_request"]["paths"]), {
            "requirements.txt", "requirements.lock", "requirements-dev.txt",
            "package.json", "package-lock.json", ".github/workflows/dependency-audit.yml",
            ".github/scripts/dependency_audit.py", ".github/tests/test_dependency_audit.py",
            ".github/dependency-audit-ignore.json", ".github/DEPENDENCY_AUDIT.md",
            "tests/test_ci_contract.py",
        })
        self.assertEqual(triggers["schedule"], [{"cron": "23 6 * * 1"}])

    def test_dependency_audits_are_hosted_read_only_and_reuse_verified_pins(self) -> None:
        workflow = yaml.safe_load(self.read(WORKFLOW_DIR / "dependency-audit.yml"))
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        self.assertEqual(set(workflow["jobs"]), {"audit"})
        job = workflow["jobs"]["audit"]
        self.assertEqual(job["runs-on"], "ubuntu-latest")
        for key in ("permissions", "container", "services", "continue-on-error", "if"):
            self.assertNotIn(key, job)
        self.assertLessEqual(job["timeout-minutes"], 20)
        steps = job["steps"]
        actions = [step["uses"] for step in steps if "uses" in step]
        self.assertEqual(len(actions), 3)
        ci_actions = {step["uses"] for ci_job in yaml.safe_load(self.read(CI_WORKFLOW))["jobs"].values()
                      for step in ci_job.get("steps", []) if "uses" in step}
        for action in actions:
            self.assertIn(action, ci_actions)
        for step in steps:
            self.assertNotIn("continue-on-error", step)
            self.assertNotIn("if", step)
        self.assertNotIn("secrets.", self.read(WORKFLOW_DIR / "dependency-audit.yml"))

    def test_dependency_audits_validate_policy_and_test_before_installing_scanners(self) -> None:
        workflow = yaml.safe_load(self.read(WORKFLOW_DIR / "dependency-audit.yml"))
        commands = [step["run"] for step in workflow["jobs"]["audit"]["steps"] if "run" in step]
        self.assertEqual(commands, [
            "python -m unittest discover -s .github/tests -p 'test_dependency_audit.py' -v",
            "python .github/scripts/dependency_audit.py --validate-only",
            'python -m venv "$RUNNER_TEMP/audit-venv"\n'
            '"$RUNNER_TEMP/audit-venv/bin/python" -m pip install --only-binary=:all: pip-audit==2.10.1\n'
            'npm install --global --ignore-scripts npm@10.9.8\n',
            '"$RUNNER_TEMP/audit-venv/bin/python" .github/scripts/dependency_audit.py',
        ])
        self.assertEqual(workflow["jobs"]["audit"]["env"]["PIP_ONLY_BINARY"], ":all:")
        policy = json.loads(self.read(ROOT / ".github/dependency-audit-ignore.json"))
        self.assertEqual(set(policy), {"version", "ignores"})
        self.assertEqual(policy["version"], 1)
        self.assertIsInstance(policy["ignores"], list)
        doc = self.read(ROOT / ".github/DEPENDENCY_AUDIT.md")
        for text in ("reason", "expires", "UTC", "--package-lock-only", "requirements.lock",
                     "requirements-dev.txt", "high", "critical", "npm:123", "GHSA-"):
            self.assertIn(text, doc)

    def read(self, path: Path) -> str:
        return path.read_text(encoding="utf-8")

    def test_ci_trigger_matches_the_documented_branch_policy(self) -> None:
        workflow = yaml.safe_load(self.read(CI_WORKFLOW))
        triggers = workflow.get("on", workflow.get(True, {}))
        contributing = self.read(ROOT / "CONTRIBUTING.md")

        self.assertEqual(triggers["pull_request"]["branches"], ["main"])
        self.assertEqual(triggers["push"]["branches"], ["**"])
        self.assertIn(
            "CI runs on every branch push and on pull requests targeting `main`.",
            contributing,
        )

    def test_secret_scan_covers_every_main_pull_request_and_weekly_dispatch(self) -> None:
        workflow = yaml.safe_load(self.read(WORKFLOW_DIR / "secret-scan.yml"))
        triggers = workflow.get("on", workflow.get(True, {}))
        self.assertEqual(set(triggers), {"pull_request", "schedule", "workflow_dispatch"})
        self.assertEqual(triggers["pull_request"], {"branches": ["main"]})
        self.assertEqual(triggers["schedule"], [{"cron": "23 7 * * 1"}])
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        self.assertEqual(set(workflow["jobs"]), {"secret-scan"})
        job = workflow["jobs"]["secret-scan"]
        self.assertEqual(job["runs-on"], "ubuntu-latest")
        for forbidden in ("if", "permissions", "services", "container", "continue-on-error"):
            self.assertNotIn(forbidden, job)
        steps = job["steps"]
        checkout = next(step for step in steps if step.get("uses", "").startswith("actions/checkout@"))
        self.assertEqual(checkout["with"], {"fetch-depth": 0, "persist-credentials": False})
        commands = "\n".join(step.get("run", "") for step in steps)
        self.assertIn("python -m unittest discover -s .github/tests -p 'test_secret_scan.py' -v", commands)
        self.assertIn('python .github/scripts/secret_scan.py scan --binary "$GITLEAKS_BINARY"', commands)
        for step in steps:
            for forbidden in ("if", "continue-on-error"):
                self.assertNotIn(forbidden, step)
        for forbidden in ("secrets.", "upload-artifact", "GITLEAKS_LICENSE"):
            self.assertNotIn(forbidden, self.read(WORKFLOW_DIR / "secret-scan.yml"))

    def test_secret_scan_runtime_paths_use_step_environment_context(self) -> None:
        workflow = yaml.safe_load(self.read(WORKFLOW_DIR / "secret-scan.yml"))
        self.assertNotIn("runner.", json.dumps(workflow.get("env", {})))
        job = workflow["jobs"]["secret-scan"]
        self.assertNotIn("runner.", json.dumps(job.get("env", {})))
        run_steps = [step for step in job["steps"] if "run" in step]
        self.assertEqual(len(run_steps), 3)
        for step in run_steps:
            with self.subTest(step=step["name"]):
                self.assertEqual(step.get("env"), {
                    "TMPDIR": "${{ runner.temp }}",
                    "GITLEAKS_BINARY": "${{ runner.temp }}/secret-scan-tools/gitleaks",
                })

    def test_python_floor_and_ceiling_are_separate_matrix_entries(self) -> None:
        workflow = yaml.safe_load(self.read(CI_WORKFLOW))
        job = workflow["jobs"]["python-source"]

        self.assertEqual(job["strategy"]["matrix"]["python-version"], ["3.12", "3.14"])
        self.assertIn("${{ matrix.python-version }}", job["name"])
        setup_step = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/setup-python@"))
        self.assertEqual(setup_step["with"]["python-version"], "${{ matrix.python-version }}")
        shard_job = workflow["jobs"]["python-unittest"]
        self.assertEqual(shard_job["strategy"]["matrix"]["python-version"], ["3.12", "3.14"])
        shard_setup = next(step for step in shard_job["steps"] if step.get("uses", "").startswith("actions/setup-python@"))
        self.assertEqual(shard_setup["with"]["python-version"], "${{ matrix.python-version }}")

    def test_bounded_ruff_gate_and_config_are_present(self) -> None:
        workflow_text = self.read(CI_WORKFLOW)
        requirements = self.read(ROOT / "requirements-dev.txt")
        pyproject = self.read(ROOT / "pyproject.toml")

        self.assertRegex(requirements, r"(?m)^ruff(?:==|>=).+$")
        self.assertIn("ruff-check:", workflow_text)
        self.assertIn("ruff check app admin_service history_service scripts tests --select E4,E7,E9,F,PGH003,PGH004", workflow_text)
        self.assertIn("select = [\"E4\", \"E7\", \"E9\", \"F\", \"PGH003\", \"PGH004\"]", pyproject)

    def test_ci_smoke_fixture_disables_live_dependencies(self) -> None:
        config = yaml.safe_load(self.read(SMOKE_CONFIG))
        compose = yaml.safe_load(self.read(SMOKE_COMPOSE))

        self.assertFalse(config["app"]["release_check_enabled"])
        self.assertFalse(config["app"]["startup_warm_cache_enabled"])
        self.assertFalse(config["app"]["startup_warm_smart_enabled"])
        self.assertEqual(config["truenas"]["host"], "http://127.0.0.1:9")
        self.assertFalse(config["ssh"]["enabled"])
        service = compose["services"]["enclosure-ui"]
        self.assertEqual(service["build"]["context"], "../..")
        self.assertEqual(service["build"]["dockerfile"], "Dockerfile")
        self.assertIn("18080:8000", service["ports"])
        self.assertIn("./ci-smoke-config.yaml:/app/config/config.yaml:ro", service["volumes"])

    def test_ci_runs_production_container_smoke_and_checks_health(self) -> None:
        workflow_text = self.read(CI_WORKFLOW)

        self.assertIn("container-smoke:", workflow_text)
        self.assertIn("docker compose -f tests/fixtures/ci-smoke.compose.yml up -d --build --wait --wait-timeout 90", workflow_text)
        self.assertIn("cleanup() {", workflow_text)
        self.assertIn(
            "docker compose -f tests/fixtures/ci-smoke.compose.yml down --volumes --remove-orphans",
            workflow_text,
        )
        self.assertIn('if [ -f "$compose_contract_root/compose.yaml" ]; then', workflow_text)
        self.assertIn("trap cleanup EXIT", workflow_text)
        self.assertIn("http://127.0.0.1:18080/livez", workflow_text)
        self.assertIn("http://127.0.0.1:18080/healthz", workflow_text)
        self.assertIn('"dependency_status": "unknown"', workflow_text)
        self.assertIn('"cache_state": "empty"', workflow_text)
        self.assertIn(
            'cp docker-compose.nonroot.yml "$compose_contract_root/nonroot.yaml"',
            workflow_text,
        )
        self.assertGreaterEqual(
            workflow_text.count('-f "$compose_contract_root/nonroot.yaml"'), 2
        )
        self.assertIn("hardened_compose_service_contracts=ok", workflow_text)
        self.assertIn(
            "probe_compose_service enclosure-admin 0 10001 0000000000000009 "
            "/app/host-prep /app/data",
            workflow_text,
        )

    def test_container_smoke_starts_hardened_compose_from_verbatim_env_example(self) -> None:
        workflow = yaml.safe_load(self.read(CI_WORKFLOW))
        steps = workflow["jobs"]["container-smoke"]["steps"]
        names = [step.get("name") for step in steps]
        step_name = "Start hardened Compose from a verbatim .env.example"
        self.assertIn(step_name, names)
        self.assertGreater(
            names.index(step_name),
            names.index("Build production image and verify cache-only health"),
        )
        build_run = steps[names.index("Build production image and verify cache-only health")]["run"]
        self.assertIn('printf \'CI_SMOKE_IMAGE_ID=%s\\n\' "$image_id" >> "$GITHUB_ENV"', build_run)
        step = steps[names.index(step_name)]
        # Only the image comes from the shell environment; .env stays unedited.
        self.assertEqual(step["env"], {"JBOD_UI_IMAGE": "${{ env.CI_SMOKE_IMAGE_ID }}"})
        run = step["run"]
        self.assertIn('cp docker-compose.yml "$env_example_root/compose.yaml"', run)
        self.assertIn('cp docker-compose.nonroot.yml "$env_example_root/nonroot.yaml"', run)
        self.assertIn('cp .env.example "$env_example_root/.env"', run)
        self.assertIn('cmp .env.example "$env_example_root/.env"', run)
        self.assertNotIn('>> "$env_example_root/.env"', run)
        self.assertNotIn('> "$env_example_root/.env"', run)
        self.assertIn('-f "$env_example_root/nonroot.yaml"', run)
        self.assertIn("compose_env_example up -d enclosure-ui", run)
        self.assertIn("trap cleanup EXIT", run)
        self.assertIn("compose_env_example down --volumes --remove-orphans", run)
        self.assertIn("http://127.0.0.1:8080/livez", run)
        self.assertIn("http://127.0.0.1:8080/healthz", run)
        self.assertIn('assert health["status"] != "down", health', run)
        self.assertIn("{{.State.Status}} {{.RestartCount}}", run)
        self.assertIn('= "running 0"', run)
        self.assertIn("env_example_hardened_compose_ui=ok restart_count=0", run)

    def test_ci_runs_admin_browser_qa_against_cleanroom_fixture_without_skips(self) -> None:
        workflow = yaml.safe_load(self.read(CI_WORKFLOW))
        config = yaml.safe_load(self.read(ADMIN_CLEANROOM_CONFIG))
        spec = self.read(ADMIN_CLEANROOM_SPEC)

        job = workflow["jobs"]["admin-browser-cleanroom"]
        commands = "\n".join(str(step.get("run", "")) for step in job["steps"])
        browser_step = next(
            step
            for step in job["steps"]
            if step.get("name") == "Run admin browser checks against the clean-room fixture"
        )
        self.assertEqual(config["systems"], [])
        self.assertFalse(config["app"]["release_check_enabled"])
        self.assertFalse(config["app"]["startup_warm_cache_enabled"])
        self.assertFalse(config["app"]["startup_warm_smart_enabled"])
        self.assertEqual(
            browser_step["env"].get("PLAYWRIGHT_ADMIN_SYNTHETIC_MUTATIONS"), "1"
        )
        self.assertEqual(
            browser_step["env"]["APP_CONFIG_PATH"],
            "/tmp/truenas-jbod-ui-admin-cleanroom/config.yaml",
        )
        self.assertIn('cp qa/fixtures/admin-cleanroom-config.yaml "$APP_CONFIG_PATH"', commands)
        self.assertIn("npm ci --ignore-scripts", commands)
        self.assertIn("npx playwright test qa/admin-operations.spec.js", commands)
        # The disposable appliance requires a hosted, bounded job with no
        # retries; defaulting to fixture mode would silently skip real SSH.
        robot, = (step for step in job["steps"] if "qa/admin-robot.spec.js" in step.get("run", ""))
        self.assertEqual(job["runs-on"], "ubuntu-latest")
        self.assertEqual(robot["env"]["ROBOT_TARGET"], "fake")
        self.assertEqual(robot["env"]["ROBOT_RUNNER"], "${{ runner.environment }}")
        self.assertIn("--retries=0", robot["run"])
        self.assertLess(robot["timeout-minutes"], job["timeout-minutes"])
        self.assertIn("http://127.0.0.1:8082/healthz", commands)
        self.assertIn('cat "$runtime_root/admin.log"', commands)
        self.assertIn("git status --short", commands)
        self.assertEqual(spec.count("test.skip("), 1)
        self.assertIn('test.skip(process.env.PLAYWRIGHT_ADMIN_SYNTHETIC_MUTATIONS !== "1"', spec)

    def test_ci_runs_admin_draft_target_ownership_fixture(self) -> None:
        workflow = yaml.safe_load(self.read(CI_WORKFLOW))
        legs = workflow["jobs"]["fixture-browser"]["strategy"]["matrix"]["include"]
        listed = [spec for leg in legs for spec in leg["specs"].split()]

        self.assertEqual(listed.count("qa/admin-draft-target-ownership.spec.js"), 1)

    def test_appliance_browser_specs_are_explicit_and_portable(self) -> None:
        contributing = self.read(ROOT / "CONTRIBUTING.md")
        ui_spec = self.read(LIVE_UI_SPEC)
        esxi_spec = self.read(LIVE_ESXI_SPEC)

        for spec in (ui_spec, esxi_spec):
            self.assertIn("PLAYWRIGHT_LIVE_APPLIANCE_QA", spec)
            self.assertIn("Live appliance QA requires", spec)
        self.assertNotRegex(
            ui_spec,
            r"orderedSystemCandidates\(systems,\s*\[\s*currentSystem\s*,",
        )
        self.assertNotRegex(ui_spec, r"20\d{2}-\d{2}-\d{2}T")
        self.assertIn(
            "PLAYWRIGHT_LIVE_APPLIANCE_QA=1 npx playwright test qa/ui-switching.spec.js qa/esxi-smoke.spec.js",
            contributing,
        )

    def test_external_actions_are_sha_pinned_with_version_comments(self) -> None:
        unpinned: list[str] = []
        uncommented: list[str] = []
        action_count = 0
        workflow_paths = sorted(
            path for path in WORKFLOW_DIR.iterdir() if path.suffix in {".yml", ".yaml"}
        )
        for workflow_path in workflow_paths:
            for match in EXTERNAL_ACTION_RE.finditer(self.read(workflow_path)):
                action = match.group("action")
                if action.startswith(("./", "docker://")):
                    continue
                action_count += 1
                if re.fullmatch(r"[0-9a-f]{40}", match.group("ref")) is None:
                    unpinned.append(f"{workflow_path.name}: {action}@{match.group('ref')}")
                if match.group("version") is None:
                    uncommented.append(f"{workflow_path.name}: {action}")
        # The topology mutation job's checkout, Node setup and Python setup
        # (#1516) are pinned exactly here, so the total below stays the
        # pinned set of every other job.
        topology = yaml.safe_load(self.read(CI_WORKFLOW))["jobs"]["topology-mutants"]
        self.assertEqual([step["uses"].split("@")[0] for step in topology["steps"] if "uses" in step],
                         ["actions/checkout", "actions/setup-node", "actions/setup-python"])
        action_count -= 3

        # Existing actions plus the trial's pinned checkout, the dispatch-only
        # screenshot capture workflow's checkout and upload, the unittest
        # gate job's checkout, Python setup, shard-result download, test-identity
        # upload and coverage upload, the GHCR release workflow's Python setup for the
        # public-demo release gate, and the image-upgrade smoke's and the
        # upgrade-scenario job's checkouts, and the pull-request docs
        # external-link workflow's checkout and Python setup, and the fixture
        # browser legs' failure-only report upload (#1191), plus the dependency
        # audit workflow's checkout, Python setup and Node setup, and the
        # published-image scan's two checkout and two Python setup uses.
        # Also count main's workflow-lint checkout and Python setup, plus the
        # secret-scan checkout and Python setup (#1513).
        # Release fixture QA uses checkout plus the Python and Node setup actions.
        # Successful setup-builder browser QA also uploads its synthetic PNGs.
        # Test removal uses its own pinned Python setup.
        # The Windows test list check adds a checkout and a Python setup (#2105).
        self.assertEqual(action_count, 65)
        self.assertEqual(unpinned, [])
        self.assertEqual(uncommented, [])

    def test_all_workflow_checkouts_disable_persisted_credentials(self) -> None:
        violations: list[str] = []
        for workflow_path in sorted(WORKFLOW_DIR.glob("*.y*ml")):
            workflow = yaml.safe_load(self.read(workflow_path))
            for job_name, job in workflow.get("jobs", {}).items():
                for step in job.get("steps", []):
                    if str(step.get("uses", "")).startswith("actions/checkout@"):
                        if step.get("with", {}).get("persist-credentials") is not False:
                            violations.append(f"{workflow_path.name}:{job_name}:{step.get('name')}")

        self.assertEqual(violations, [])

    def test_all_workflow_npm_ci_commands_ignore_lifecycle_scripts(self) -> None:
        violations: list[str] = []
        for workflow_path in sorted(WORKFLOW_DIR.glob("*.y*ml")):
            workflow = yaml.safe_load(self.read(workflow_path))
            for job_name, job in workflow.get("jobs", {}).items():
                for step in job.get("steps", []):
                    for line in str(step.get("run", "")).splitlines():
                        if re.search(r"(?:^|\s)npm\s+ci(?:\s|$)", line) and "--ignore-scripts" not in line:
                            violations.append(f"{workflow_path.name}:{job_name}:{step.get('name')}")

        self.assertEqual(violations, [])

    def test_all_workflow_runtime_python_installs_use_hashed_requirements_lock(self) -> None:
        unlocked_installs: list[str] = []
        unlocked_caches: list[str] = []
        unhashed_lock_installs: list[str] = []
        mixed_lock_and_dev: list[str] = []
        locked_jobs: set[tuple[str, str]] = set()

        for workflow_path in sorted(WORKFLOW_DIR.glob("*.y*ml")):
            workflow = yaml.safe_load(self.read(workflow_path))
            for job_name, job in workflow.get("jobs", {}).items():
                for step in job.get("steps", []):
                    step_label = f"{workflow_path.name}:{job_name}:{step.get('name')}"
                    if str(step.get("uses", "")).startswith("actions/setup-python@"):
                        cache_paths = str(step.get("with", {}).get("cache-dependency-path", ""))
                        if "requirements.txt" in cache_paths:
                            unlocked_caches.append(step_label)
                    for line in str(step.get("run", "")).splitlines():
                        if re.search(r"\bpip\s+install\b", line):
                            if re.search(r"\brequirements\.txt\b", line):
                                unlocked_installs.append(f"{step_label}: {line.strip()}")
                            if re.search(r"\brequirements\.lock\b", line):
                                locked_jobs.add((workflow_path.name, job_name))
                                if "--require-hashes" not in line:
                                    unhashed_lock_installs.append(f"{step_label}: {line.strip()}")
                                if "requirements-dev.txt" in line:
                                    mixed_lock_and_dev.append(f"{step_label}: {line.strip()}")

        self.assertEqual(unlocked_installs, [])
        self.assertEqual(unlocked_caches, [])
        self.assertEqual(unhashed_lock_installs, [])
        self.assertEqual(mixed_lock_and_dev, [])

        expected_locked_jobs = {
            ("ci.yml", "python-unittest"),
            ("ci.yml", "python-source"),
            ("ci.yml", "admin-browser-cleanroom"),
            ("ci.yml", "fixture-browser"),
            ("ci.yml", "topology-mutants"),
            ("public-docs-links.yml", "external-links"),
            ("publish-public-demo.yml", "verify"),
            ("release-fixtures.yml", "release-fixtures"),
        }
        self.assertTrue(
            expected_locked_jobs.issubset(locked_jobs),
            f"Missing locked runtime installs for: {sorted(expected_locked_jobs - locked_jobs)}",
        )

        ci = yaml.safe_load(self.read(CI_WORKFLOW))
        compare_step = next(
            step
            for step in ci["jobs"]["python-source"]["steps"]
            if "run_test_shard.py compare" in str(step.get("run", ""))
        )
        compare_run = str(compare_step["run"])
        self.assertIn("requirements.lock", compare_run)
        self.assertIn('"$base_python" -m pip install --require-hashes -r "$base_dir/requirements.lock"', compare_run)
        self.assertIn('"$base_python" -m pip install -r "$base_dir/requirements-dev.txt"', compare_run)

    def test_release_tag_expression_is_passed_via_step_environment(self) -> None:
        workflow = yaml.safe_load(self.read(PUBLISH_GHCR_WORKFLOW))
        prep_step = next(
            step
            for step in workflow["jobs"]["publish"]["steps"]
            if step.get("name") == "Resolve publish tags"
        )

        self.assertEqual(prep_step["env"]["RELEASE_TAG"], "${{ github.event.release.tag_name }}")
        self.assertNotIn("${{ github.event.release.tag_name }}", prep_step["run"])
        self.assertIn('release_tag="$RELEASE_TAG"', prep_step["run"])

    def test_current_source_fixture_jobs_install_runtime_requirements_before_generation(self) -> None:
        jobs = (
            (CI_WORKFLOW, "fixture-browser"),
            (PUBLISH_PUBLIC_DEMO_WORKFLOW, "verify"),
        )
        for workflow_path, job_name in jobs:
            with self.subTest(workflow=workflow_path.name, job=job_name):
                workflow = yaml.safe_load(self.read(workflow_path))
                steps = workflow["jobs"][job_name]["steps"]
                setup_index = next(
                    index
                    for index, step in enumerate(steps)
                    if str(step.get("uses", "")).startswith("actions/setup-python@")
                )
                install_index = next(
                    index
                    for index, step in enumerate(steps)
                    if "python -m pip install --require-hashes -r requirements.lock" in str(step.get("run", ""))
                )
                generator_index = next(
                    index
                    for index, step in enumerate(steps)
                    if "python scripts/build_current_source_browser_fixture.py" in str(step.get("run", ""))
                )

                self.assertLess(setup_index, install_index)
                self.assertLess(install_index, generator_index)
                self.assertNotIn("requirements-dev.txt", str(steps[install_index].get("run", "")))

    def test_public_demo_publish_workflow_is_reserved_for_main_and_dispatch(self) -> None:
        workflow = yaml.safe_load(self.read(PUBLISH_PUBLIC_DEMO_WORKFLOW))
        triggers = workflow.get("on", workflow.get(True, {}))

        self.assertEqual(set(triggers), {"push", "workflow_dispatch"})
        self.assertEqual(triggers["push"]["branches"], ["main"])
        self.assertEqual(triggers["push"]["paths"], ["public-demo/**"])

    def test_ordinary_pull_requests_have_one_current_source_public_demo_browser_validation(self) -> None:
        current_source_build = (
            'python scripts/build_public_demo.py --output "$PUBLIC_DEMO_ARTIFACT" '
            '--source-revision "$(git rev-parse HEAD)"'
        )
        browser_command = "npx playwright test qa/public-demo.spec.js --retries=0"
        validations: list[tuple[str, str]] = []

        for workflow_path in (CI_WORKFLOW, PUBLISH_PUBLIC_DEMO_WORKFLOW):
            workflow = yaml.safe_load(self.read(workflow_path))
            triggers = workflow.get("on", workflow.get(True, {}))
            if "pull_request" not in triggers:
                continue
            for job_name, job in workflow["jobs"].items():
                commands = "\n".join(str(step.get("run", "")) for step in job.get("steps", []))
                if current_source_build in commands and browser_command in commands:
                    validations.append((workflow_path.name, job_name))

        self.assertEqual(validations, [("ci.yml", "fixture-browser")])
        ci = yaml.safe_load(self.read(CI_WORKFLOW))
        # The browser legs report through the stable required check (#1191).
        self.assertEqual(ci["jobs"]["public-demo-artifact"]["name"], "Checked-in public demo artifact")
        self.assertIn("fixture-browser", ci["jobs"]["public-demo-artifact"]["needs"])

    def test_the_browser_legs_start_without_waiting_for_the_source_gates(self) -> None:
        # #1191: the legs use nothing the source gates produce, so they need
        # only the route job; the required check carries both source gates.
        ci = yaml.safe_load(self.read(CI_WORKFLOW))
        self.assertEqual(ci["jobs"]["fixture-browser"]["needs"], ["route"])
        self.assertEqual(
            sorted(ci["jobs"]["public-demo-artifact"]["needs"]),
            ["fixture-browser", "javascript-source", "python-source", "route"],
        )

    def test_the_sole_public_demo_validation_always_runs_on_pull_requests(self) -> None:
        # With the publish workflow off pull_request, this job is the only PR
        # browser check of current source, so nothing may route it to skipped.
        ci = yaml.safe_load(self.read(CI_WORKFLOW))
        self.assertEqual(ci["jobs"]["fixture-browser"]["if"], "needs.route.outputs.run == 'true'")
        self.assertEqual(
            ci["jobs"]["public-demo-artifact"]["if"],
            "${{ !cancelled() && needs.route.outputs.run == 'true' }}",
        )
        route_script = ci["jobs"]["route"]["steps"][0]["run"]

        with tempfile.TemporaryDirectory() as raw:
            temp = Path(raw)
            bin_dir = temp / "bin"
            bin_dir.mkdir()
            for tool in ("gh", "sleep"):
                fake = bin_dir / tool
                fake.write_text("#!/bin/sh\necho unexpected >&2\nexit 97\n", encoding="utf-8")
                fake.chmod(0o755)
            output = temp / "github-output"
            env = dict(
                os.environ,
                EVENT_NAME="pull_request",
                BRANCH_NAME="feature/example",
                GH_REPO="example/project",
                GITHUB_OUTPUT=str(output),
                PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            )
            result = subprocess.run(
                ["bash", "-e", "-o", "pipefail"],
                input=route_script.encode("utf-8"),
                env=env,
                capture_output=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr.decode("utf-8"))
            self.assertEqual(output.read_text(encoding="utf-8"), "run=true\n")
            self.assertNotIn(b"unexpected", result.stderr)

    def test_public_demo_artifact_and_browser_smoke_remain_in_ci(self) -> None:
        spec = self.read(PUBLIC_DEMO_SPEC)
        self.assertNotIn("test.skip", spec)
        self.assertIn("SLOT_FOCUS_ARTIFACT", spec)

        for workflow_path in (CI_WORKFLOW, PUBLISH_PUBLIC_DEMO_WORKFLOW):
            with self.subTest(workflow=workflow_path.name):
                workflow_text = self.read(workflow_path)
                self.assertIn("python scripts/check_public_demo_artifact.py public-demo", workflow_text)
                self.assertIn("python scripts/build_current_source_browser_fixture.py", workflow_text)
                self.assertIn("SLOT_FOCUS_ARTIFACT:", workflow_text)
                self.assertIn("npx playwright test qa/public-demo.spec.js --retries=0", workflow_text)
                self.assertIn("npm ci --ignore-scripts", workflow_text)
                self.assertIn('rm -rf "$fixture_root"', workflow_text)
                self.assertIn("git status --short", workflow_text)

        current_source_build = (
            'python scripts/build_public_demo.py --output "$PUBLIC_DEMO_ARTIFACT" '
            '--source-revision "$(git rev-parse HEAD)"'
        )
        ci_text = self.read(CI_WORKFLOW)
        self.assertIn(current_source_build, ci_text)
        self.assertIn(
            "PUBLIC_DEMO_ARTIFACT: ${{ runner.temp }}/truenas-jbod-ui-current-source-browser/public-demo.html",
            ci_text,
        )
        self.assertNotIn("PUBLIC_DEMO_ARTIFACT: public-demo/index.html", ci_text)
        self.assertIn('node --test --test-reporter=tap "${demo_tests[@]}"', ci_text)

        # Publication validates the exact checked-in bytes; current-source pull
        # request behavior stays in the required CI check above.
        publish_text = self.read(PUBLISH_PUBLIC_DEMO_WORKFLOW)
        self.assertIn("PUBLIC_DEMO_ARTIFACT: public-demo/index.html", publish_text)
        self.assertNotIn(current_source_build, publish_text)

    def test_screenshot_capture_workflow_is_dispatch_only_pinned_and_read_only(self) -> None:
        workflow = yaml.safe_load(self.read(CAPTURE_SCREENSHOTS_WORKFLOW))
        lock = json.loads(self.read(ROOT / "package-lock.json"))
        locked_playwright = lock["packages"]["node_modules/@playwright/test"]["version"]
        triggers = workflow.get("on", workflow.get(True, {}))
        job = workflow["jobs"]["capture"]
        commands = "\n".join(str(step.get("run", "")) for step in job["steps"])

        self.assertEqual(set(triggers), {"workflow_dispatch"})
        self.assertIn("ref", triggers["workflow_dispatch"]["inputs"])
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        self.assertNotIn("permissions", job)
        image = job["container"]["image"]
        expected_tag = f"mcr.microsoft.com/playwright:v{locked_playwright}-jammy"
        self.assertRegex(image, rf"^{re.escape(expected_tag)}@sha256:[0-9a-f]{{64}}$")
        self.assertEqual(job["env"]["CONTAINER_IMAGE"], image)
        self.assertEqual(job["env"]["CONTAINER_TAG"], expected_tag)
        self.assertEqual(job["env"]["PLAYWRIGHT_VERSION"], locked_playwright)
        self.assertNotIn("runner.", json.dumps(job["env"]))
        self.assertNotIn("runner.", json.dumps(job["container"]))
        self.assertIn('printf \'container image: %s\\n\' "$CONTAINER_IMAGE"', commands)
        self.assertIn('printf \'container tag: %s\\n\' "$CONTAINER_TAG"', commands)
        ref_check = next(
            step
            for step in job["steps"]
            if step.get("name") == "Require the requested ref to be the checked-out commit SHA"
        )
        self.assertEqual(ref_check["env"]["REQUESTED_REF"], "${{ inputs.ref }}")
        self.assertIn('[[ ! "$REQUESTED_REF" =~ ^[0-9a-f]{40}$ ]]', ref_check["run"])
        self.assertIn(
            'git config --global --add safe.directory "$GITHUB_WORKSPACE"',
            ref_check["run"],
        )
        self.assertIn('resolved_ref="$(git rev-parse HEAD)"', ref_check["run"])
        self.assertIn('[ "$resolved_ref" != "$REQUESTED_REF" ]', ref_check["run"])
        self.assertEqual(
            [step.get("name") for step in job["steps"][:3]],
            [
                "Check out the dispatched ref",
                "Require the requested ref to be the checked-out commit SHA",
                "Prepare the candidate directory and the run log",
            ],
        )
        prepare = job["steps"][2]["run"]
        self.assertIn('candidate_dir="$RUNNER_TEMP/public-demo-screenshot-candidate"', prepare)
        self.assertIn('>> "$GITHUB_ENV"', prepare)
        self.assertNotIn("safe.directory", prepare)
        self.assertTrue(
            all("$CANDIDATE_DIR" not in str(step.get("run", "")) for step in job["steps"][:2])
        )

        self.assertEqual(commands.count("node scripts/capture_public_demo_screenshots.js"), 2)
        self.assertIn('cmp -s "$CANDIDATE_DIR/run-1/$name" "$CANDIDATE_DIR/run-2/$name"', commands)
        self.assertIn("the capture is not byte-reproducible in this environment", commands)
        self.assertIn("npm ci --ignore-scripts", commands)
        self.assertIn("scripts/check_public_screenshots.py --report", commands)
        self.assertIn(
            'sha256sum ./*.png | tee sha256sums.txt',
            commands,
        )
        self.assertIn("fc-match", commands)
        self.assertIn("git status --short", commands)
        for forbidden in ("git push", "git commit", "gh pr ", "gh release", "peter-evans"):
            with self.subTest(forbidden=forbidden):
                self.assertNotIn(forbidden, self.read(CAPTURE_SCREENSHOTS_WORKFLOW))

        upload = next(
            step
            for step in job["steps"]
            if str(step.get("uses", "")).startswith("actions/upload-artifact@")
        )
        self.assertEqual(upload["with"]["retention-days"], 14)
        self.assertEqual(upload["with"]["if-no-files-found"], "error")
        self.assertEqual(
            upload["with"]["path"], "${{ env.CANDIDATE_DIR }}"
        )

    def test_screenshot_capture_doc_matches_the_complete_workflow_image_pin(self) -> None:
        workflow = yaml.safe_load(self.read(CAPTURE_SCREENSHOTS_WORKFLOW))
        job = workflow["jobs"]["capture"]
        docs = self.read(ROOT / "docs" / "SCREENSHOT_CAPTURE.md")

        def assert_pin(text: str) -> None:
            match = re.search(r"^\| Container image \| `([^`]+)` \|$", text, re.MULTILINE)
            self.assertIsNotNone(match)
            self.assertEqual(match.group(1), job["container"]["image"])
            self.assertIn(
                f'https://mcr.microsoft.com/v2/playwright/manifests/'
                f'v{job["env"]["PLAYWRIGHT_VERSION"]}-jammy', text,
            )

        assert_pin(docs)
        image = job["container"]["image"]
        tag = job["env"]["CONTAINER_TAG"]
        for wrong_image in (tag, f'{tag}@sha256:{"0" * 64}'):
            with self.subTest(image=wrong_image), self.assertRaises(AssertionError):
                assert_pin(docs.replace(image, wrong_image))

    def test_screenshot_capture_doc_preserves_stable_only_and_pending_qualification(self) -> None:
        docs = self.read(ROOT / "docs" / "SCREENSHOT_CAPTURE.md")
        self.assertIn("Ordinary pull requests and prereleases do not regenerate", docs)
        self.assertIn("only for an approved stable release", docs)
        self.assertIn("has not yet been runtime-qualified", docs)
        self.assertIn("does not qualify this image", docs)

    def test_release_checklist_uses_and_reviews_the_dispatch_capture_artifact(self) -> None:
        checklist = self.read(RELEASE_CHECKLIST)
        screenshot_section = checklist.split("## Screenshots", 1)[1].split("\n## ", 1)[0]

        for required in (
            "capture-public-demo-screenshots.yml",
            "full commit SHA",
            "qualification_only=false",
            "public-demo-screenshot-candidate",
            "gh run download",
            "sha256sum --check sha256sums.txt",
            "proposed-manifest.json",
            "platform-fonts.json",
            "capture.log",
            "SCREENSHOT_CAPTURE.md",
        ):
            with self.subTest(required=required):
                self.assertIn(required, screenshot_section)
        self.assertNotIn(
            "node scripts/capture_public_demo_screenshots.js",
            screenshot_section,
        )

    def test_screenshot_capture_ref_guard_admits_container_checkout_ownership(self) -> None:
        workflow = yaml.safe_load(self.read(CAPTURE_SCREENSHOTS_WORKFLOW))
        guard = workflow["jobs"]["capture"]["steps"][1]["run"]
        head = subprocess.check_output(
            ["git", "rev-parse", "HEAD"],
            cwd=ROOT,
            text=True,
        ).strip()

        with tempfile.TemporaryDirectory() as home:
            result = subprocess.run(
                ["bash", "-c", guard],
                cwd=ROOT,
                env={
                    **os.environ,
                    "GITHUB_WORKSPACE": str(ROOT),
                    "GIT_TEST_ASSUME_DIFFERENT_OWNER": "1",
                    "HOME": home,
                    "REQUESTED_REF": head,
                },
                capture_output=True,
                text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(
                f"directory = {ROOT}",
                (Path(home) / ".gitconfig").read_text(encoding="utf-8"),
            )

    def test_screenshot_capture_qualification_run_cannot_pass_as_a_candidate(self) -> None:
        workflow = yaml.safe_load(self.read(CAPTURE_SCREENSHOTS_WORKFLOW))
        triggers = workflow.get("on", workflow.get(True, {}))
        inputs = triggers["workflow_dispatch"]["inputs"]
        job = workflow["jobs"]["capture"]
        docs = self.read(ROOT / "docs" / "SCREENSHOT_CAPTURE.md")
        capture_step = next(
            run
            for run in (str(step.get("run", "")) for step in job["steps"])
            if "proposed-manifest.json" in run
        )
        upload = next(
            step
            for step in job["steps"]
            if str(step.get("uses", "")).startswith("actions/upload-artifact@")
        )

        self.assertEqual(inputs["qualification_only"]["type"], "boolean")
        self.assertIs(inputs["qualification_only"]["default"], True)
        self.assertIn("commit SHA", inputs["ref"]["description"])
        self.assertEqual(job["env"]["QUALIFICATION_ONLY"], "${{ inputs.qualification_only }}")
        self.assertIn('if [ "$QUALIFICATION_ONLY" = "true" ]', capture_step)
        self.assertIn("public-demo-screenshot-qualification", str(upload["with"]["name"]))
        self.assertIn("public-demo-screenshot-candidate", str(upload["with"]["name"]))
        self.assertIn("public-demo-screenshot-qualification", docs)

    def test_screenshot_capture_checks_the_fonts_chromium_actually_used(self) -> None:
        workflow = yaml.safe_load(self.read(CAPTURE_SCREENSHOTS_WORKFLOW))
        job = workflow["jobs"]["capture"]
        runs = [str(step.get("run", "")) for step in job["steps"]]
        probe_step = next(run for run in runs if "report_public_demo_platform_fonts.js" in run)
        fc_match_step = next(run for run in runs if "fc-match" in run)
        script = self.read(ROOT / "scripts" / "report_public_demo_platform_fonts.js")

        self.assertIn(
            'node scripts/report_public_demo_platform_fonts.js "$CANDIDATE_DIR/platform-fonts.json"',
            probe_step,
        )
        # The expected families are compared against the platform fonts Chromium
        # reported, not against fc-match, whose output stays informational.
        for variable in ("EXPECTED_SANS_FALLBACK", "EXPECTED_MONO_FALLBACK"):
            with self.subTest(variable=variable):
                self.assertIn(variable, probe_step)
                self.assertNotIn(variable, fc_match_step)
        self.assertEqual(job["env"]["EXPECTED_SANS_FALLBACK"], "Liberation Sans")
        self.assertEqual(job["env"]["EXPECTED_MONO_FALLBACK"], "WenQuanYi Zen Hei Mono")
        self.assertIn("probes.sans.dominant_family", probe_step)
        self.assertIn("probes.mono.dominant_family", probe_step)
        self.assertIn('"$CANDIDATE_DIR/platform-fonts.json"', probe_step)

        for fragment in (
            "CSS.getPlatformFontsForNode",
            "DOM.enable",
            "CSS.enable",
            "DOM.getDocument",
            "DOM.querySelector",
            "newCDPSession",
            "glyphCount",
            "dominant_family",
        ):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, script)

    def test_screenshot_capture_doc_quotes_the_pinned_fallback_families(self) -> None:
        """docs/SCREENSHOT_CAPTURE.md must not drift from the enforced pins (#528)."""

        workflow = yaml.safe_load(self.read(CAPTURE_SCREENSHOTS_WORKFLOW))
        env = workflow["jobs"]["capture"]["env"]
        docs = self.read(ROOT / "docs" / "SCREENSHOT_CAPTURE.md")

        for variable in ("EXPECTED_SANS_FALLBACK", "EXPECTED_MONO_FALLBACK"):
            with self.subTest(variable=variable):
                family = env[variable]
                self.assertTrue(family, f"{variable} is unpinned in the workflow")
                self.assertTrue(
                    any(
                        f"`{variable}`" in line and f"`{family}`" in line
                        for line in docs.splitlines()
                    ),
                    f"the capture doc does not name the pinned {variable}",
                )
        self.assertNotIn("Both are empty until", docs)
        self.assertIn("re-qualify", docs.lower())

    def test_public_demo_pages_request_allowlist_is_probe_specific(self) -> None:
        spec = self.read(PUBLIC_DEMO_SPEC)

        self.assertIn(
            'const CHROME_LOCALHOST_DEVTOOLS_PROBE = "/.well-known/appspecific/com.chrome.devtools.json";',
            spec,
        )
        self.assertIn("function isExpectedPagesRequest(requestURL)", spec)
        self.assertIn("requestPath === CHROME_LOCALHOST_DEVTOOLS_PROBE", spec)
        self.assertIn("const unexpectedPagesRequests = fixture.requests.filter", spec)
        self.assertIn("expect(unexpectedPagesRequests).toEqual([])", spec)
        self.assertNotIn(
            'fixture.requests.every((request) => request.startsWith("/truenas-jbod-ui/"))',
            spec,
        )

    def test_pull_requests_that_change_public_docs_keep_the_external_link_check(self) -> None:
        # The publish workflow no longer runs on pull_request, so this workflow
        # is the only online link check a README or Wiki change gets before merge.
        workflow = yaml.safe_load(self.read(PUBLIC_DOCS_LINKS_WORKFLOW))
        triggers = workflow.get("on", workflow.get(True, {}))
        self.assertEqual(triggers["pull_request"]["branches"], ["main"])
        paths = triggers["pull_request"]["paths"]
        for path in (
            ".github/workflows/public-docs-links.yml",
            "README.md",
            "wiki/**",
            "scripts/check_public_docs.py",
        ):
            self.assertIn(path, paths)
        commands = "\n".join(
            str(step.get("run", "")) for step in workflow["jobs"]["external-links"]["steps"]
        )
        self.assertIn("python scripts/check_public_docs.py --check-external", commands)
        self.assertEqual(workflow["permissions"], {"contents": "read"})

    def test_public_docs_screenshots_and_deployment_readback_are_release_gates(self) -> None:
        ci = self.read(CI_WORKFLOW)
        publish = self.read(PUBLISH_PUBLIC_DEMO_WORKFLOW)

        for workflow_text in (ci, publish):
            self.assertIn("python scripts/check_public_docs.py", workflow_text)
            self.assertIn("python scripts/check_public_screenshots.py", workflow_text)
        self.assertIn("source_sha: ${{ github.sha }}", publish)
        self.assertIn("page_url: ${{ steps.deployment.outputs.page_url }}", publish)
        self.assertIn("scripts/check_public_demo_deployment.py", publish)
        self.assertIn("PUBLIC_DEMO_URL:", publish)
        self.assertIn("--grep \"published public demo\"", publish)

    def test_pages_jobs_require_main_and_check_out_only_the_event_sha(self) -> None:
        jobs = yaml.safe_load(self.read(PUBLISH_PUBLIC_DEMO_WORKFLOW))["jobs"]
        main = "github.ref == 'refs/heads/main'"
        dispatch = "github.event_name == 'workflow_dispatch'"
        self.assertEqual(set(jobs), {"verify", "deploy", "readback"})
        for name, job in jobs.items():
            with self.subTest(job=name):
                self.assertEqual(job.get("if"), main if name == "verify" else f"{main} && {dispatch}")
                checkouts = [s for s in job["steps"] if s.get("uses", "").startswith("actions/checkout@")]
                if name == "deploy":
                    self.assertFalse(checkouts)  # The write-capable job never executes repo content.
                    self.assertEqual(job["permissions"], {"pages": "write", "id-token": "write"})
                    self.assertEqual(job["needs"], "verify")
                    self.assertEqual(job["steps"][0]["name"], "Recheck main before deployment")
                    self.assertNotIn("if", job["steps"][0])
                    self.assertTrue(job["steps"][1]["uses"].startswith("actions/deploy-pages@"))
                else:
                    self.assertEqual(checkouts, [job["steps"][0]])
                    self.assertEqual(checkouts[0]["with"]["ref"], "${{ github.sha }}")
                    self.assertIs(checkouts[0]["with"]["persist-credentials"], False)
                    guard = job["steps"][1]
                    self.assertEqual(guard["name"], "Require dispatched SHA at current main tip")
                    self.assertEqual(guard["if"], dispatch)

    @unittest.skipIf(os.name == "nt", "Pages admission runs under Bash on Linux")
    def test_pages_tip_guards_fail_closed_on_stale_or_unavailable_main(self) -> None:
        jobs = yaml.safe_load(self.read(PUBLISH_PUBLIC_DEMO_WORKFLOW))["jobs"]
        steps = {step["name"]: step for job in jobs.values() for step in job["steps"]}
        self.assertIn("Require dispatched SHA at current main tip", steps)
        checkout_guard = steps["Require dispatched SHA at current main tip"]["run"]
        self.assertEqual(checkout_guard, jobs["verify"]["steps"][1]["run"])
        self.assertEqual(checkout_guard, jobs["readback"]["steps"][1]["run"])
        deploy_guard = steps["Recheck main before deployment"]["run"]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            remote, checkout = root / "project.git", root / "job"
            def git(*args):
                return subprocess.check_output(["git", *args], cwd=root, stderr=subprocess.PIPE, text=True).strip()
            git("init", "-q", "--bare", "--initial-branch=main", str(remote))
            git("clone", "-q", str(remote), str(checkout))
            def advance():
                git("-C", str(checkout), "-c", "user.name=Test", "-c", "user.email=test@example.test",
                    "commit", "-qm", "fixture", "--allow-empty")
                git("-C", str(checkout), "push", "-q", "origin", "HEAD:refs/heads/main")
                return git("-C", str(checkout), "rev-parse", "HEAD")
            selected = advance()
            env = {"PATH": os.environ["PATH"], "HOME": tmp, "GITHUB_SHA": selected,
                   "GITHUB_SERVER_URL": root.as_uri(), "GITHUB_REPOSITORY": "project"}
            def check(script, cwd, expected):
                result = subprocess.run(["bash", "-c", script], cwd=cwd, env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode == 0, expected, result.stderr)
            check(checkout_guard, checkout, True)
            check(deploy_guard, root, True)
            newer = advance()
            # Leave a stale tracking ref in the checkout. Only a fresh fetch discovers the move.
            git("-C", str(checkout), "checkout", "--detach", selected)
            git("-C", str(checkout), "update-ref", "refs/remotes/origin/main", selected)
            check(checkout_guard, checkout, False)
            check(deploy_guard, root, False)
            env["GITHUB_SHA"] = newer
            check(checkout_guard, checkout, False)  # Remote and event agree, checkout is wrong.
            git("-C", str(checkout), "checkout", "--detach", newer)
            remote.rename(root / "unavailable.git")
            check(checkout_guard, checkout, False)
            check(deploy_guard, root, False)

    def test_pages_readback_checks_llms_without_shell_template_interpolation(self) -> None:
        workflow = yaml.safe_load(self.read(PUBLISH_PUBLIC_DEMO_WORKFLOW))
        readback = workflow["jobs"]["readback"]
        self.assertEqual(readback["if"], "github.ref == 'refs/heads/main' && github.event_name == 'workflow_dispatch'")
        step = next(step for step in readback["steps"] if step["name"] == "Require exact anonymous Pages bytes")
        self.assertEqual(step["env"]["PAGES_URL"], "${{ needs.deploy.outputs.page_url }}")
        self.assertNotIn("${{", step["run"])
        self.assertIn('--url "$PAGES_URL"', step["run"])
        self.assertIn("--llms public-demo/llms.txt", step["run"])

    def test_public_demo_source_revision_jobs_checkout_full_history(self) -> None:
        expected_jobs = {
            CI_WORKFLOW: ("python-unittest", "python-source", "fixture-browser"),
            PUBLISH_PUBLIC_DEMO_WORKFLOW: ("verify",),
        }

        for workflow_path, job_names in expected_jobs.items():
            workflow = yaml.safe_load(self.read(workflow_path))
            for job_name in job_names:
                with self.subTest(workflow=workflow_path.name, job=job_name):
                    checkout = next(
                        step
                        for step in workflow["jobs"][job_name]["steps"]
                        if str(step.get("uses", "")).startswith("actions/checkout@")
                    )
                    self.assertEqual(checkout.get("with", {}).get("fetch-depth"), 0)

    def test_release_checklist_public_demo_commands_supply_both_required_artifacts(self) -> None:
        checklist = self.read(ROOT / "docs" / "RELEASE_CHECKLIST.md")
        public_demo_commands = [
            line
            for line in checklist.splitlines()
            if "npx playwright test" in line and "qa/public-demo.spec.js" in line
        ]

        self.assertGreaterEqual(len(public_demo_commands), 2)
        for command in public_demo_commands:
            with self.subTest(command=command):
                self.assertIn("PUBLIC_DEMO_ARTIFACT", command)
                self.assertIn("SLOT_FOCUS_ARTIFACT", command)
        self.assertGreaterEqual(
            checklist.count("scripts/build_current_source_browser_fixture.py --output"),
            len(public_demo_commands),
        )

    def test_release_checklist_browser_fixture_cleanup_is_unique_and_failure_safe(self) -> None:
        checklist = self.read(ROOT / "docs" / "RELEASE_CHECKLIST.md")
        release_start = checklist.index("- if the release changes public-demo behavior or data")
        release_end = checklist.index("## Config And Examples", release_start)
        release_section = checklist[release_start:release_end]
        powershell_marker = "    ```powershell\n"
        self.assertEqual(release_section.count(powershell_marker), 1)
        powershell_start = release_section.index(powershell_marker) + len(powershell_marker)
        powershell_end = release_section.index("\n    ```", powershell_start)
        powershell = release_section[powershell_start:powershell_end]

        self.assertIn("trap 'rm -f -- \"$slot_focus_artifact\"' EXIT", checklist)
        self.assertIn("trap - EXIT", checklist)
        self.assertIn(
            "$slot_focus_artifact = [System.IO.Path]::GetTempFileName()",
            powershell,
        )
        self.assertNotIn("PUBLIC_DEMO_LOCAL_HISTORY", powershell)
        self.assertIn("finally {", powershell)

        self.assertIn(
            "Remove-Item Env:PUBLIC_DEMO_ARTIFACT -ErrorAction SilentlyContinue",
            powershell,
        )
        self.assertIn(
            "Remove-Item Env:SLOT_FOCUS_ARTIFACT -ErrorAction SilentlyContinue",
            powershell,
        )
        self.assertIn(
            """    } finally {
        Remove-Item Env:PUBLIC_DEMO_ARTIFACT -ErrorAction SilentlyContinue
        Remove-Item Env:SLOT_FOCUS_ARTIFACT -ErrorAction SilentlyContinue
    }""",
            powershell,
        )
        self.assertIn(
            "Remove-Item -LiteralPath $slot_focus_artifact -ErrorAction SilentlyContinue",
            powershell,
        )
        self.assertNotIn("set PUBLIC_DEMO_LOCAL_HISTORY=1", powershell)
        self.assertNotIn(r"%TEMP%\truenas-jbod-ui-slot-focus.html", powershell)

    def test_release_cleanup_contract_rejects_a_block_relocated_outside_the_sequence(
        self,
    ) -> None:
        checklist_path = ROOT / "docs" / "RELEASE_CHECKLIST.md"
        checklist = self.read(checklist_path)
        cleanup = """    } finally {
        Remove-Item Env:PUBLIC_DEMO_ARTIFACT -ErrorAction SilentlyContinue
        Remove-Item Env:SLOT_FOCUS_ARTIFACT -ErrorAction SilentlyContinue
    }"""
        mutated = checklist.replace(cleanup, "", 1) + f"\n```powershell\n{cleanup}\n```\n"
        case = CIWorkflowContractTests(
            "test_release_checklist_browser_fixture_cleanup_is_unique_and_failure_safe"
        )
        case.read = lambda _path: mutated  # type: ignore[method-assign]

        with self.assertRaises(AssertionError):
            case.test_release_checklist_browser_fixture_cleanup_is_unique_and_failure_safe()

    def test_dependabot_keeps_immutable_actions_maintained(self) -> None:
        config = yaml.safe_load(self.read(ROOT / ".github" / "dependabot.yml"))
        actions_entries = [
            item
            for item in config["updates"]
            if item.get("package-ecosystem") == "github-actions"
        ]

        self.assertEqual(len(actions_entries), 1)
        self.assertEqual(actions_entries[0]["directory"], "/")
        self.assertEqual(actions_entries[0]["schedule"]["interval"], "weekly")

    def test_changelog_entry_gate_runs_only_for_pull_requests_without_pr_code_execution(self) -> None:
        workflow = yaml.safe_load(self.read(CI_WORKFLOW))
        job = workflow["jobs"]["changelog-entry"]

        self.assertEqual(job["name"], "Changelog entry")
        self.assertEqual(job["if"], "github.event_name == 'pull_request'")
        self.assertEqual(job["permissions"], {"contents": "read", "pull-requests": "read"})
        checkout = next(
            step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/checkout@")
        )
        self.assertEqual(checkout["with"]["fetch-depth"], 0)
        gate_step = next(
            step for step in job["steps"] if "check_changelog_entry.py" in str(step.get("run", ""))
        )
        # The base is read from the checked-out merge commit. The base recorded
        # in the event goes stale as soon as another pull request merges.
        self.assertNotIn("ref", checkout["with"])
        self.assertNotIn("PR_BASE_SHA", gate_step["env"])
        self.assertNotIn("--base", gate_step["run"])
        self.assertEqual(gate_step["env"]["PR_HEAD_SHA"], "${{ github.event.pull_request.head.sha }}")
        self.assertIn('--merged-head "$PR_HEAD_SHA"', gate_step["run"])
        self.assertIn("--head HEAD", gate_step["run"])
        self.assertEqual(gate_step["env"]["PR_NUMBER"], "${{ github.event.pull_request.number }}")
        self.assertNotIn("${{", gate_step["run"])
        self.assertIn('--labels "$labels"', gate_step["run"])

    def test_test_removal_admission_runs_from_base_with_read_only_permissions(self) -> None:
        workflow = yaml.safe_load(self.read(WORKFLOW_DIR / "test-removal.yml"))
        triggers = workflow.get("on", workflow.get(True))
        self.assertEqual(set(triggers), {"pull_request_target"})
        self.assertEqual(triggers["pull_request_target"]["branches"], ["main"])
        self.assertEqual(set(triggers["pull_request_target"]["types"]),
                         {"opened", "edited", "reopened", "synchronize", "labeled", "unlabeled"})
        self.assertEqual(workflow["permissions"], {"contents": "read", "pull-requests": "read"})
        job = workflow["jobs"]["compare"]
        self.assertNotIn("permissions", job)
        self.assertNotIn("if", job)
        self.assertNotIn("continue-on-error", job)
        setup, step = job["steps"]
        self.assertEqual(setup["uses"], "actions/setup-python@6d4fd22b20465ccc0f7354476588e8df7c9ca0e0")
        self.assertEqual(setup["with"], {"python-version": "3.12"})
        self.assertNotIn("env", setup)
        for action in (setup, step):
            self.assertNotIn("if", action)
            self.assertNotIn("continue-on-error", action)
        self.assertEqual(job["name"], "Test removal admission")
        self.assertEqual(step["env"]["TRUSTED_SHA"], "${{ github.workflow_sha }}")
        self.assertEqual(step["env"]["PR_HEAD"], "${{ github.event.pull_request.head.sha }}")
        self.assertNotIn("${{", step["run"])
        self.assertNotIn("checkout", step["run"])
        self.assertIn('git show "$TRUSTED_SHA:.github/scripts/test_removal.py"', step["run"])
        self.assertIn('refs/pull/$PR_NUMBER/merge:refs/ci/merge', step["run"])
        self.assertIn('python -I "$RUNNER_TEMP/test_removal.py" refs/ci/merge "$PR_HEAD"', step["run"])

    def test_pr_label_workflow_never_checks_out_or_runs_pull_request_code(self) -> None:
        workflow = yaml.safe_load(self.read(WORKFLOW_DIR / "pr-labels.yml"))
        triggers = workflow.get("on", workflow.get(True, {}))

        # The Actions policy blocks pull_request_target here (#1915).
        self.assertEqual(set(triggers), {"push", "schedule", "workflow_dispatch"})
        self.assertEqual(triggers["push"], {"branches": ["main"]})
        self.assertEqual(workflow["jobs"]["label"]["if"], "github.ref == 'refs/heads/main'")
        self.assertEqual(workflow["permissions"], {"pull-requests": "write"})
        self.assertNotIn("permissions", workflow["jobs"]["label"])
        for job_name, job in workflow["jobs"].items():
            for step in job["steps"]:
                with self.subTest(job=job_name, step=step.get("name")):
                    self.assertNotIn("uses", step)
                    self.assertNotIn("${{", str(step.get("run", "")))
        label_step = workflow["jobs"]["label"]["steps"][0]
        self.assertEqual(set(label_step["env"]), {"GH_TOKEN", "GH_REPO"})
        for mapping in (
            "feat) want+=(enhancement)",
            "fix) want+=(bug)",
            "perf) want+=(performance)",
            "docs) want+=(documentation)",
            "test) want+=(tests)",
            "ci) want+=(ci)",
            "refactor|chore|build) want+=(internal)",
            "security) want+=(security)",
        ):
            self.assertIn(mapping, label_step["run"])
        self.assertRegex(
            label_step["run"],
            r"\*\) return 0 ;;",
        )

    def test_pr_label_workflow_uses_rest_without_graphql_pr_commands(self) -> None:
        workflow = yaml.safe_load(self.read(WORKFLOW_DIR / "pr-labels.yml"))
        label_step = workflow["jobs"]["label"]["steps"][0]
        script = label_step["run"]

        self.assertNotIn("gh pr ", script)
        self.assertIn('gh api "repos/$GH_REPO/pulls?state=all&sort=updated&direction=desc&per_page=100"', script)
        self.assertIn('gh api --method POST "repos/$GH_REPO/issues/$number/labels"', script)
        self.assertIn(
            'gh api --method DELETE "repos/$GH_REPO/issues/$number/labels/$label"',
            script,
        )

    def test_release_checklist_collects_bounded_branch_metadata_and_keeps_wiki_publication_owner_gated(self) -> None:
        checklist = self.read(ROOT / "docs" / "RELEASE_CHECKLIST.md")
        contributing = self.read(ROOT / "CONTRIBUTING.md")

        merged_pr_command = next(
            line for line in checklist.splitlines() if "gh pr list -R gcs8/truenas-jbod-ui" in line
        )
        self.assertIn("--limit 1000", merged_pr_command)
        self.assertNotIn("merged:", merged_pr_command)
        self.assertIn(
            "--json number,mergedAt,labels,mergeCommit,baseRefName,headRefName,isCrossRepository",
            merged_pr_command,
        )
        self.assertIn(
            "--limit 1000 --json "
            "number,mergedAt,labels,mergeCommit,baseRefName,headRefName,isCrossRepository",
            " ".join(contributing.split()),
        )
        checklist_text = " ".join(checklist.split())
        self.assertIn("No release command may push the wiki automatically", checklist_text)
        self.assertIn("only its distinct publication row may remain `Blocked`", checklist_text)

    def test_dependencies_category_precedes_internal_for_mixed_label_prs(self) -> None:
        config = yaml.safe_load(self.read(ROOT / ".github" / "release.yml"))
        titles = [category["title"] for category in config["changelog"]["categories"]]

        self.assertLess(titles.index("Dependencies"), titles.index("Internal"))

    def test_release_notes_categories_follow_the_documented_label_order(self) -> None:
        config = yaml.safe_load(self.read(ROOT / ".github" / "release.yml"))

        self.assertEqual(config["changelog"]["exclude"]["labels"], ["no-changelog"])
        self.assertEqual(
            [(category["title"], category["labels"]) for category in config["changelog"]["categories"]],
            [
                ("Breaking changes", ["breaking"]),
                ("Security", ["security"]),
                ("Features", ["enhancement"]),
                ("Fixes", ["bug"]),
                ("Performance", ["performance"]),
                ("Documentation", ["documentation"]),
                ("Dependencies", ["dependencies"]),
                ("Internal", ["internal", "tests", "ci"]),
            ],
        )

    def test_contributing_documents_blocking_and_report_only_checks(self) -> None:
        contributing = self.read(ROOT / "CONTRIBUTING.md")

        self.assertIn("## CI blocking policy", contributing)
        for required_check in (
            "Diff hygiene",
            "Python compile and unittest (3.12)",
            "Python compile and unittest (3.14)",
            "Bounded Ruff",
            "Production container smoke",
            "JavaScript syntax and npm lock",
            "Checked-in public demo artifact",
            "Admin clean-room browser QA",
            "Image-only upgrade smoke",
            "Changelog entry",
        ):
            self.assertIn(required_check, contributing)
        self.assertIn("The per-shard\ncollection itself is report-only", contributing)
        self.assertIn("CodeQL is report-only", contributing)


class CoverageFloorTests(unittest.TestCase):
    """#1514: the required 3.14 gate fails when a package loses coverage."""

    def run_floor(self, totals: dict[str, str]) -> tuple[int, str]:
        gate = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["python-source"]
        step, = (step for step in gate["steps"] if "--format=total" in str(step.get("run", "")))
        self.assertEqual(step["if"], "matrix.python-version == '3.14'")
        self.assertNotIn("continue-on-error", step)
        with tempfile.TemporaryDirectory() as raw:
            fake = Path(raw) / "coverage"
            cases = "".join(f"  *--include={package}/\\**) echo '{total}' ;;\n" for package, total in totals.items())
            fake.write_text(f'#!/bin/sh\ncase "$*" in\n{cases}  *) exit 1 ;;\nesac\n', encoding="utf-8")
            fake.chmod(0o755)
            result = subprocess.run(
                ["bash", "-e"], input=step["run"], text=True, capture_output=True, check=False,
                env={**os.environ, "PATH": f"{raw}{os.pathsep}{os.environ['PATH']}"},
            )
        return result.returncode, result.stdout

    def test_each_package_has_its_own_floor(self) -> None:
        measured = {"app": "93.20", "admin_service": "88.98", "history_service": "89.10", "scripts": "73.28"}
        self.assertEqual(self.run_floor(measured)[0], 0)
        for package in measured:
            for low in ("60.00", ""):
                with self.subTest(package=package, total=low):
                    code, output = self.run_floor({**measured, package: low})
                    self.assertEqual(code, 1)
                    self.assertIn(f"::error::Coverage of {package} is", output)
                    self.assertEqual(output.count("::error::"), 1)


class CIRunsOncePerPullRequestTests(unittest.TestCase):
    """#541: one CI run per head commit, no CANCELLED required check."""

    def read(self, path: Path) -> str:
        return path.read_text(encoding="utf-8")

    def test_push_runs_defer_to_the_pull_request_run_for_the_same_branch(self) -> None:
        workflow = yaml.safe_load(self.read(CI_WORKFLOW))
        route = workflow["jobs"]["route"]
        script = route["steps"][0]["run"]

        self.assertEqual(route["outputs"]["run"], "${{ steps.decide.outputs.run }}")
        self.assertEqual(route["permissions"]["pull-requests"], "read")
        self.assertIn('if [ "${EVENT_NAME}" != "push" ]', script)
        self.assertIn(
            'gh pr list --repo "$GH_REPO" --head "$BRANCH_NAME" --base main --state open',
            script,
        )
        self.assertIn('echo "run=false" >> "$GITHUB_OUTPUT"', script)

    def test_push_runs_only_defer_to_pull_requests_this_workflow_runs(self) -> None:
        workflow = yaml.safe_load(self.read(CI_WORKFLOW))
        triggers = workflow.get("on", workflow.get(True, {}))
        script = workflow["jobs"]["route"]["steps"][0]["run"]

        # `pull_request` fires only for pull requests into main. A stacked
        # branch whose open pull request targets another branch therefore gets
        # no pull_request run, so its push run must not defer to it.
        self.assertEqual(triggers["pull_request"]["branches"], ["main"])
        self.assertIn(
            'gh pr list --repo "$GH_REPO" --head "$BRANCH_NAME" --base main --state open',
            script,
        )

    def test_every_billable_job_is_gated_on_the_routing_decision(self) -> None:
        workflow = yaml.safe_load(self.read(CI_WORKFLOW))

        for name in (
            "diff-hygiene",
            "python-unittest",
            "python-source",
            "ruff-check",
            "javascript-source",
            "container-smoke",
            "admin-browser-cleanroom",
            "fixture-browser",
            "public-demo-artifact",
            "image-upgrade-smoke",
            "image-upgrade-scenarios",
            "topology-mutants",
            "windows-portable-tests",
        ):
            job = workflow["jobs"][name]
            needs = job["needs"]
            needs = [needs] if isinstance(needs, str) else needs
            self.assertIn("route", needs, name)
            self.assertIn("needs.route.outputs.run == 'true'", job["if"], name)

    def test_the_routing_gate_skips_rather_than_cancels(self) -> None:
        workflow = yaml.safe_load(self.read(CI_WORKFLOW))
        contributing = self.read(ROOT / "CONTRIBUTING.md")

        self.assertEqual(
            workflow["concurrency"]["group"],
            "ci-preflight-${{ github.ref }}${{ github.ref == 'refs/heads/main' && format('-{0}', github.run_id) || '' }}",
        )
        self.assertEqual(
            workflow["concurrency"]["cancel-in-progress"],
            "${{ github.ref != 'refs/heads/main' }}",
        )
        self.assertIn(
            "A branch push whose branch already has an open pull request skips",
            contributing,
        )
        self.assertIn(
            "A zero-result lookup receives one 15-second recheck",
            " ".join(contributing.split()),
        )

    def test_codeql_does_not_run_twice_for_branches_with_pull_requests(self) -> None:
        workflow = yaml.safe_load(self.read(WORKFLOW_DIR / "codeql.yml"))
        triggers = workflow.get("on", workflow.get(True, {}))

        self.assertEqual(triggers["push"]["branches"], ["main"])
        self.assertEqual(triggers["pull_request"]["branches"], ["main"])

    def test_pr_label_job_does_not_cancel_itself_on_every_push(self) -> None:
        workflow = yaml.safe_load(self.read(WORKFLOW_DIR / "pr-labels.yml"))
        triggers = workflow.get("on", workflow.get(True, {}))

        self.assertFalse({"pull_request", "pull_request_target"} & set(triggers))
        self.assertIs(workflow["concurrency"]["cancel-in-progress"], False)

    def test_changelog_gate_advises_outside_contributors_instead_of_blocking(self) -> None:
        workflow = yaml.safe_load(self.read(CI_WORKFLOW))
        step = workflow["jobs"]["changelog-entry"]["steps"][-1]

        self.assertEqual(
            step["env"]["PR_AUTHOR_ASSOCIATION"],
            "${{ github.event.pull_request.author_association }}",
        )
        self.assertIn("OWNER|MEMBER|COLLABORATOR)", step["run"])
        self.assertIn("--advisory", step["run"])

    def test_fixture_only_browser_specs_run_in_ci(self) -> None:
        workflow = yaml.safe_load(self.read(CI_WORKFLOW))
        job = workflow["jobs"]["fixture-browser"]
        step = next(step for step in job["steps"] if step.get("name") == "Run fixture-only browser specs")
        listed = [spec for leg in job["strategy"]["matrix"]["include"] for spec in leg["specs"].split()]
        for spec in (
            "qa/chassis-row-overflow.spec.js",
            "qa/connections-clear-selection.spec.js",
            "qa/connections-overflow.spec.js",
            "qa/header-and-disk-path-layout.spec.js",
            "qa/heatmap-temperature-bands.spec.js",
            "qa/offline-snapshot.spec.js",
            "qa/saved-view-selection.spec.js",
            "qa/ui-a11y-narrow-layout.spec.js",
            "qa/ui-coverage.spec.js",
            "qa/ui-coverage-primary-crawl.spec.js",
            "qa/ui-scope-safety.spec.js",
            "qa/upgrade-notice.spec.js",
        ):
            with self.subTest(spec=spec):
                self.assertTrue((ROOT / spec).is_file())
                self.assertEqual(listed.count(spec), 1)
                self.assertNotIn("PLAYWRIGHT_LIVE_APPLIANCE_QA", self.read(ROOT / spec))
        self.assertIn("--retries=0", step["run"])
        self.assertIn("git status --short", step["run"])
        # The standalone spec shares registration with an already-selected
        # entry point, keeping frontend regressions covered without a workflow delta.
        entry = self.read(ROOT / "qa/header-and-disk-path-layout.spec.js")
        for suite in ("fabric-stale-refresh", "smart-browser-ownership"):
            with self.subTest(suite=suite):
                self.assertIn(f'require("./fixture-suites/{suite}")', entry)
                self.assertTrue((ROOT / f"qa/fixture-suites/{suite}.js").is_file())
                self.assertIn(
                    f'require("./fixture-suites/{suite}")',
                    self.read(ROOT / f"qa/{suite}.spec.js"),
                )
        contributing = self.read(ROOT / "CONTRIBUTING.md")
        self.assertIn("Run fixture-only browser specs", contributing)

    def test_contributing_documents_how_to_satisfy_the_changelog_check(self) -> None:
        contributing = " ".join(self.read(ROOT / "CONTRIBUTING.md").split())

        self.assertIn("How to satisfy the `Changelog entry` check", contributing)
        self.assertIn(
            "Outside contributors cannot apply labels, so the gate runs in advisory mode",
            contributing,
        )


RENOVATE_CONFIG = ROOT / "renovate.json"
ROUTINE_GROUP = "routine dependency updates"
OWN_IMAGE = "ghcr.io/gcs8/truenas-jbod-ui"


RENOVATE_MATCHERS = {
    "matchPackageNames",
    "matchUpdateTypes",
    "matchDatasources",
    "matchManagers",
    "matchFileNames",
}


def renovate_effective(
    rules: list[dict],
    package: str,
    update_type: str,
    datasource: str,
    manager: str | None = None,
    file_name: str | None = None,
) -> dict:
    """Merge the repository packageRules that apply to one update, in order.

    Renovate applies matching packageRules in order with later rules winning,
    and appends repository rules after the self-hosted global rules, so the
    keys the repository sets here are the effective ones for that update.
    A rule scoped to a manager or file applies only when the caller names
    that manager or file; an unknown matcher fails instead of matching all.
    """
    effective: dict = {}
    for rule in rules:
        unknown = {key for key in rule if key.startswith("match")} - RENOVATE_MATCHERS
        if unknown:
            raise AssertionError(f"renovate_effective does not model {sorted(unknown)}")
        if package not in rule.get("matchPackageNames", [package]):
            continue
        if update_type not in rule.get("matchUpdateTypes", [update_type]):
            continue
        if datasource not in rule.get("matchDatasources", [datasource]):
            continue
        if "matchManagers" in rule and manager not in rule["matchManagers"]:
            continue
        if "matchFileNames" in rule and file_name not in rule["matchFileNames"]:
            continue
        effective.update({key: value for key, value in rule.items() if not key.startswith("match")})
    return effective


def renovate_regex(pattern: str) -> re.Pattern[str]:
    """A Renovate `/regex/` file pattern as a Python regex (globs are rejected)."""

    if len(pattern) < 2 or not pattern.startswith("/") or not pattern.endswith("/"):
        raise AssertionError(f"use an anchored /regex/ file pattern, not {pattern!r}")
    return re.compile(pattern[1:-1])


# Renovate 44.x pip-compile manager (lib/modules/manager/pip-compile/common.ts):
# the header command it reruns, the uv options it accepts, and the options
# that must carry their value after '=' (a space-separated value is rejected).
RENOVATE_PIP_COMPILE_HEADER = re.compile(r"^(?:#.*?\r?\n)+# {4}(?P<command>\S*)(?P<arguments> .*?)?\r?\n")
RENOVATE_UV_FLAGS = {"--no-strip-extras", "--universal", "--generate-hashes", "--emit-index-url", "--all-extras"}
RENOVATE_UV_VALUE_OPTIONS = {
    "--constraints",
    "--constraint",
    "--python-version",
    "--no-emit-package",
    "--prerelease",
    "--format",
    "--resolution",
    "--fork-strategy",
    "--exclude-newer",
    "--exclude-newer-package",
    "--group",
    "--override",
    "--overrides",
    "--output-file",
    "--extra",
    "--extra-index-url",
    "--index-url",
}


def renovate_uv_header_command(lock_text: str) -> dict:
    """Parse a uv lock header the way Renovate's pip-compile manager does."""

    match = RENOVATE_PIP_COMPILE_HEADER.match(lock_text)
    if match is None:
        raise AssertionError("requirements.lock has no autogenerated command header")
    if match["command"] != "uv":
        raise AssertionError(f"requirements.lock header runs {match['command']!r}, not uv")
    argv = (match["arguments"] or "").split()
    if argv[:2] != ["pip", "compile"]:
        raise AssertionError(f"requirements.lock header is not 'uv pip compile': {argv[:2]}")
    parsed: dict = {"sources": [], "flags": set(), "options": {}}
    for arg in argv[2:]:
        if not arg.startswith("-"):
            parsed["sources"].append(arg)
            continue
        option, has_value, value = arg.partition("=")
        if option in RENOVATE_UV_VALUE_OPTIONS and has_value:
            parsed["options"][option] = value
        elif option in RENOVATE_UV_VALUE_OPTIONS:
            raise AssertionError(f"Renovate needs {option}=VALUE, not a space-separated value")
        elif arg in RENOVATE_UV_FLAGS:
            parsed["flags"].add(arg)
        else:
            raise AssertionError(f"Renovate's pip-compile manager rejects {arg}")
    return parsed


class RenovatePolicyContractTests(unittest.TestCase):
    """#1073: Renovate's grouped routine PR must only carry updates CI can pass."""

    def setUp(self) -> None:
        config = json.loads(RENOVATE_CONFIG.read_text(encoding="utf-8"))
        self.assertNotIn("extends", config, "repository rules layer on the self-hosted global config")
        self.config = config
        self.rules = config["packageRules"]
        for rule in self.rules:
            self.assertTrue(rule.get("description"), rule)

    def test_the_projects_own_image_is_never_pinned_or_updated(self) -> None:
        for update_type in ("pinDigest", "digest", "major", "minor", "patch"):
            with self.subTest(update_type=update_type):
                effective = renovate_effective(self.rules, OWN_IMAGE, update_type, "docker")
                self.assertIs(effective.get("enabled"), False)

        tracked = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT).decode().split("\0")
        compose_files = [name for name in tracked if re.fullmatch(r"docker-compose[\w.-]*\.ya?ml", name)]
        self.assertIn("docker-compose.yml", compose_files)
        images = []
        for name in compose_files:
            services = (yaml.safe_load((ROOT / name).read_text(encoding="utf-8")) or {}).get("services") or {}
            images.extend(str(service.get("image", "")) for service in services.values())
        own_images = [image for image in images if OWN_IMAGE in image]
        self.assertTrue(own_images)
        for image in own_images:
            with self.subTest(image=image):
                # `latest` stays the operator-facing compatibility default; a
                # digest would freeze every fresh install on an old build.
                self.assertEqual(image, "${JBOD_UI_IMAGE:-ghcr.io/gcs8/truenas-jbod-ui:latest}")

    def test_python_base_image_stays_on_a_ci_tested_minor(self) -> None:
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        base = re.search(
            r"^FROM python:(?P<minor>3\.\d+)-slim(?:@sha256:[0-9a-f]{64})?$", dockerfile, re.MULTILINE
        )
        if base is None:
            self.fail("the base image must be python:3.N-slim, optionally digest-pinned")
        workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
        tested = workflow["jobs"]["python-unittest"]["strategy"]["matrix"]["python-version"]
        # Every compiled requirement needs a wheel for this minor; CI proves
        # that only for the matrix minors (zstandard had no cp315 wheel).
        self.assertIn(base["minor"], tested)

        for update_type in ("major", "minor"):
            with self.subTest(update_type=update_type):
                effective = renovate_effective(self.rules, "python", update_type, "docker")
                self.assertIs(effective.get("dependencyDashboardApproval"), True)
                self.assertIn("groupName", effective)
                self.assertIsNone(effective["groupName"])
        for update_type in ("pinDigest", "digest"):
            with self.subTest(update_type=update_type):
                effective = renovate_effective(self.rules, "python", update_type, "docker")
                self.assertNotIn("enabled", effective)
                self.assertNotIn("dependencyDashboardApproval", effective)
                self.assertNotIn("groupName", effective)

    def test_playwright_capture_toolchain_waits_for_dashboard_approval_as_one_group(self) -> None:
        groups = set()
        for package, datasource, update_types in (
            ("mcr.microsoft.com/playwright", "docker", ("pinDigest", "digest", "major", "minor", "patch")),
            ("@playwright/test", "npm", ("major", "minor", "patch")),
        ):
            for update_type in update_types:
                with self.subTest(package=package, update_type=update_type):
                    effective = renovate_effective(self.rules, package, update_type, datasource)
                    self.assertIs(effective.get("dependencyDashboardApproval"), True)
                    self.assertNotIn(effective.get("groupName"), (None, ROUTINE_GROUP))
                    groups.add(effective.get("groupName"))
        # The capture image tag must equal the locked @playwright/test version
        # (test_screenshot_capture_workflow_is_dispatch_only_pinned_and_read_only).
        self.assertEqual(len(groups), 1)

    def test_pip_compile_manager_owns_requirements_lock(self) -> None:
        # Owner decision D-TNJ-20261114-RENOVATE-PY: Renovate bumps a pin in
        # requirements.txt and regenerates requirements.lock in the same commit.
        manager = self.config.get("pip-compile")
        self.assertIsInstance(manager, dict, "renovate.json must configure the pip-compile manager")
        self.assertNotIn("enabled", manager)
        # The runner is Renovate 44.x, where fileMatch is the old, migrated name.
        self.assertNotIn("fileMatch", manager)
        patterns = [renovate_regex(pattern) for pattern in manager.get("managerFilePatterns", [])]
        matched = {
            name
            for name in ("requirements.lock", "requirements.txt", "requirements-dev.txt")
            if any(pattern.search(name) for pattern in patterns)
        }
        # Renovate matches the compiled output; it finds the source in the header.
        self.assertEqual(matched, {"requirements.lock"})

    def test_requirements_lock_header_is_a_command_renovate_can_rerun(self) -> None:
        # Controls: the parser refuses what Renovate's own parser refuses.
        good = "# x\n#    uv pip compile requirements.txt --universal --python-version=3.12 --output-file=r.lock\n"
        self.assertEqual(renovate_uv_header_command(good)["options"]["--python-version"], "3.12")
        for header in (
            "#    uv pip compile requirements.txt --python-version 3.12 --output-file=r.lock\n",
            "#    uv pip compile requirements.txt -o r.lock\n",
            "#    uv pip compile requirements.txt --no-header --output-file=r.lock\n",
            "#    pip-compile requirements.txt --output-file=r.lock\n",
        ):
            with self.subTest(header=header), self.assertRaises(AssertionError):
                renovate_uv_header_command("# x\n" + header)

        lock = (ROOT / "requirements.lock").read_text(encoding="utf-8")
        command = renovate_uv_header_command(lock)

        self.assertEqual(command["sources"], ["requirements.txt"])
        self.assertEqual(command["options"].get("--output-file"), "requirements.lock")
        self.assertEqual(command["flags"], {"--universal", "--generate-hashes"})
        # Renovate installs this Python for the rerun; the image runs the same minor.
        base = re.search(r"^FROM python:(?P<minor>3\.\d+)-slim", (ROOT / "Dockerfile").read_text(encoding="utf-8"), re.M)
        if base is None:
            self.fail("the base image must be python:3.N-slim")
        self.assertEqual(command["options"].get("--python-version"), base["minor"])

    def test_pip_requirements_leaves_the_lock_source_to_pip_compile(self) -> None:
        # Two managers editing requirements.txt in one branch fight over the
        # same lines; pip-compile edits it and reruns the lock instead.
        for update_type in ("major", "minor", "patch"):
            with self.subTest(update_type=update_type):
                source = renovate_effective(
                    self.rules, "boto3", update_type, "pypi", manager="pip_requirements", file_name="requirements.txt"
                )
                self.assertIs(source.get("enabled"), False)
                compiled = renovate_effective(
                    self.rules, "boto3", update_type, "pypi", manager="pip-compile", file_name="requirements.txt"
                )
                self.assertNotIn("enabled", compiled)
                dev = renovate_effective(
                    self.rules, "ruff", update_type, "pypi", manager="pip_requirements", file_name="requirements-dev.txt"
                )
                self.assertNotIn("enabled", dev)

    def test_uv_lock_resolution_refuses_dependency_build_code(self) -> None:
        # Hashes are emitted after metadata resolution. A PEP 517 sdist can
        # run its backend before any dependency PR is available for review.
        # Renovate 44.206.0 rejects --no-build in the command header, so uv
        # must pick up this repository policy while rerunning that command.
        policy_path = ROOT / "uv.toml"
        self.assertTrue(policy_path.is_file(), "uv.toml must refuse source builds during lock resolution")
        policy = tomllib.loads(policy_path.read_text(encoding="utf-8"))
        self.assertIs(policy.get("no-build"), True)
        self.assertIs(policy.get("pip", {}).get("no-build", True), True)

    def test_dependabot_no_longer_updates_python(self) -> None:
        config = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8"))
        ecosystems = [item.get("package-ecosystem") for item in config["updates"]]

        # Dependabot cannot regenerate requirements.lock; Renovate owns Python.
        self.assertNotIn("pip", ecosystems)
        self.assertNotIn("uv", ecosystems)
        self.assertIn("npm", ecosystems)
        self.assertIn("github-actions", ecosystems)


class TopologyMutationScopeTests(unittest.TestCase):
    """#1516: the topology mutation job runs whenever anything its runners
    mutate, import or read changes, and its scope step cannot skip a run."""

    def _step(self) -> str:
        job = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))["jobs"]["topology-mutants"]
        return next(step["run"] for step in job["steps"] if step.get("id") == "scope")

    def _pattern(self, name: str = "pattern") -> re.Pattern[str]:
        found = re.search(rf"^\s*{name}='([^']+)'$", self._step(), re.M)
        self.assertIsNotNone(found)
        return re.compile(found.group(1))

    def _backend_runner(self):
        spec = importlib.util.spec_from_file_location("topology_backend_scope", ROOT / "tests" / "mutation" / "run_topology_backend_mutants.py")
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def _frontend_tests(self) -> dict:
        with (ROOT / "tests" / "mutation" / "topology_frontend_tests.json").open(encoding="utf-8") as handle:
            return json.load(handle)

    def _python_non_prod_imports(self) -> set[str]:
        # Follow local tests.* and scripts.* imports (including in-method ones)
        # from the backend runner's MODULES. Skip tests/test_inventory.py: a
        # 24k-line file from which tests/test_sas_fabric.py:88 only imports
        # build_inventory_service (re-exported from tests/inventory_fixtures.py);
        # edits to it wait for pushes to main.
        queue = [f"{module.replace('.', '/')}.py" for module in self._backend_runner().MODULES]
        seen: set[str] = set()
        while queue:
            relpath = queue.pop()
            if relpath in seen:
                continue
            seen.add(relpath)
            tree = ast.parse((ROOT / relpath).read_text(encoding="utf-8"), filename=relpath)
            names: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    names.update(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    names.add(node.module)
                    names.update(f"{node.module}.{alias.name}" for alias in node.names)
            for name in names:
                parts = name.split(".")
                if parts[0] not in {"tests", "scripts"}:
                    continue
                for length in range(len(parts), 0, -1):
                    candidate = Path(*parts[:length]).with_suffix(".py").as_posix()
                    if candidate != "tests/test_inventory.py" and (ROOT / candidate).is_file():
                        queue.append(candidate)
                        break
        return seen

    def _python_closure(self) -> set[str]:
        modules = list(self._backend_runner().MODULES)
        self.assertTrue(modules)
        script = (
            "import importlib, os, sys\n"
            f"for name in {modules!r}: importlib.import_module(name)\n"
            "root = os.getcwd() + os.sep\n"
            "print('\\n'.join(sorted({os.path.relpath(m.__file__) for m in list(sys.modules.values())"
            " if getattr(m, '__file__', None) and m.__file__.startswith(root)})))\n"
        )
        env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
        files: set[str] = set()
        # The import closure needs the application's dependencies; a job that
        # installs only the workflow tooling still checks everything else.
        if importlib.util.find_spec("pydantic") is not None:
            result = subprocess.run([sys.executable, "-c", script], cwd=ROOT, capture_output=True, text=True, env=env, check=True)
            files = set(filter(None, result.stdout.splitlines()))
            self.assertIn("app/services/sas_fabric_core.py", files)
        files |= self._python_non_prod_imports()
        files |= {path for _name, (path, _old, _new) in self._backend_mutants().items()}
        return files

    def _backend_mutants(self) -> dict:
        return self._backend_runner().MUTANTS

    def _javascript_closure(self) -> set[str]:
        listed = self._frontend_tests()
        queue = [ROOT / file for stage in listed["stages"] for file in stage]
        seen: set[Path] = set()
        files: set[str] = set()
        while queue:
            path = queue.pop()
            if path in seen or not path.is_file():
                continue
            seen.add(path)
            files.add(path.relative_to(ROOT).as_posix())
            if path.suffix not in {".js", ".cjs"}:
                continue
            source = path.read_text(encoding="utf-8")
            for target in re.findall(r"require\(\"(\.{1,2}/[^\"]+)\"\)", source):
                base = (path.parent / target).resolve()
                queue.extend(candidate for candidate in (base, base.with_name(base.name + ".js"), base.with_name(base.name + ".json"), base / "index.js") if candidate.is_file())
            # Repository paths a test reads by name, whole directories too.
            for literal in re.findall(r"\"((?:app|qa|tests|history_service)/[^\"\s]*)\"", source):
                named = ROOT / literal
                if named.is_dir():
                    queue.extend(item for item in named.rglob("*") if item.is_file())
                elif named.is_file():
                    queue.append(named)
        files |= {path.relative_to(ROOT).as_posix() for path in (ROOT / "app" / "static").glob("sas_fabric_topology*.js")}
        return files

    def test_the_scope_covers_every_file_the_runners_mutate_import_or_read(self) -> None:
        pattern = self._pattern()
        pr_pattern = self._pattern("pr_pattern")
        harness = {path.relative_to(ROOT).as_posix() for path in (ROOT / "tests" / "mutation").iterdir() if path.is_file()}
        js_closure = self._javascript_closure()
        shared = {
            "app/templates/sas_fabric.html", "app/static/sas_fabric_transport.js", "package.json", "package-lock.json",
            "requirements.txt", "requirements.lock", "requirements-dev.txt", ".github/workflows/ci.yml",
        }
        expected = self._python_closure() | js_closure | harness | shared
        for required in ("tests/js/helpers/fabric_topology_geometry.js", "app/static/sas_fabric_topology_evidence.js", "tests/mutation/topology_frontend_mutants.json"):
            self.assertIn(required, expected)
        uncovered = sorted(path for path in expected if not pattern.match(path))
        self.assertEqual(uncovered, [])
        # A change elsewhere does not run the job.
        self.assertIsNone(pattern.match("docs/USAGE.md"))
        # On pull requests (#1191), the narrow filter still covers every mutated
        # file, listed topology test, fixture/helper they read (derived from the
        # tests' own imports and reads, except tests/test_inventory.py),
        # mutation harness file, lock file, and ci.yml, and is a subset of the
        # wide pattern.
        pr_expected = (
            {path for _name, (path, _old, _new) in self._backend_mutants().items()}
            | self._python_non_prod_imports()
            | {path for path in js_closure if not path.startswith(("app/", "history_service/"))}
            | {path.relative_to(ROOT).as_posix() for path in (ROOT / "app" / "static").glob("sas_fabric_topology*.js")}
            | {path.relative_to(ROOT).as_posix() for path in (ROOT / "qa" / "ui-crawl").rglob("*") if path.is_file()}
            | {path.relative_to(ROOT).as_posix() for path in (ROOT / "tests" / "fixtures" / "sas_fabric").rglob("*") if path.is_file()}
            | {path.relative_to(ROOT).as_posix() for path in (ROOT / "tests" / "mutation").rglob("*") if path.is_file()}
            | shared
            | {
                "app/static/sas_fabric_view.js",
                "app/static/sas_fabric_topology.css",
                "qa/ui-states.json",
                "scripts/preview_system_sas_fabric.py",
                "tests/test_topology_mutation_runners.py",
                "tests/js/fabric_aggregate_provenance.test.js",
            }
        )
        self.assertEqual(sorted(path for path in pr_expected if not pr_pattern.match(path)), [])
        self.assertEqual(sorted(path for path in pr_expected if not pattern.match(path)), [])
        self.assertIsNotNone(pattern.match("tests/test_inventory.py"))
        for unrelated in (
            "app/services/backup_health.py",
            "app/static/app.js",
            "app/static/style.css",
            "history_service/service.py",
            "tests/test_inventory.py",
            "docs/USAGE.md",
        ):
            self.assertIsNone(pr_pattern.match(unrelated), unrelated)

    def _run_scope(self, changes: list[str], *, event_name: str = "push") -> str:
        with tempfile.TemporaryDirectory() as scratch:
            repo = Path(scratch)
            git = ["git", "-c", "user.name=ci", "-c", "user.email=ci@example.invalid", "-c", "commit.gpgsign=false"]
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            (repo / "README").write_text("base\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run([*git, "commit", "-q", "-m", "base"], cwd=repo, check=True)
            base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()
            for name in changes:
                target = repo / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text("changed\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run([*git, "commit", "-q", "-m", "change"], cwd=repo, check=True)
            output = repo / "output"
            env = {
                **os.environ,
                "EVENT_NAME": event_name,
                "BEFORE_SHA": base if event_name == "push" else "",
                "PR_BASE_SHA": base if event_name == "pull_request" else "",
                "GITHUB_OUTPUT": str(output),
                "RUNNER_TEMP": scratch,
            }
            subprocess.run(["bash", "-c", self._step()], cwd=repo, env=env, check=True, capture_output=True, text=True)
            return output.read_text(encoding="utf-8").strip()

    @unittest.skipIf(os.name == "nt", "the CI step is Bash on Linux")
    def test_the_scope_step_runs_on_a_covered_change_however_long_the_change_list(self) -> None:
        self.assertEqual(self._run_scope(["tests/js/helpers/fabric_topology_geometry.js"]), "run=true")
        self.assertEqual(self._run_scope(["docs/only.md"]), "run=false")
        # A covered file first, then thousands of long unrelated names: the
        # match must not be lost to an early-closed pipe.
        many = ["app/static/sas_fabric_topology.js"] + [f"docs/unrelated/{'x' * 150}-{index:05d}.md" for index in range(2500)]
        self.assertEqual(self._run_scope(many), "run=true")
        self.assertNotIn("| grep", self._step())

    @unittest.skipIf(os.name == "nt", "the CI step is Bash on Linux")
    def test_pull_requests_narrow_the_scope_while_pushes_and_dispatch_stay_wide(self) -> None:
        self.assertEqual(self._run_scope(["app/services/backup_health.py"], event_name="pull_request"), "run=false")
        self.assertEqual(self._run_scope(["tests/test_inventory.py"], event_name="pull_request"), "run=false")
        self.assertEqual(self._run_scope(["app/static/sas_fabric_topology.js"], event_name="pull_request"), "run=true")
        self.assertEqual(self._run_scope(["app/services/sas_fabric_core.py"], event_name="pull_request"), "run=true")
        self.assertEqual(self._run_scope(["qa/ui-states.json"], event_name="pull_request"), "run=true")
        self.assertEqual(self._run_scope(["app/services/backup_health.py"], event_name="push"), "run=true")
        self.assertEqual(self._run_scope(["tests/test_inventory.py"], event_name="push"), "run=true")
        self.assertEqual(self._run_scope(["docs/only.md"], event_name="workflow_dispatch"), "run=true")

    def test_the_scope_covers_the_files_the_tests_read_at_run_time(self) -> None:
        # Read only while the tests run (an import inside a test, a script a
        # test runs as a child process, a JSON file a helper opens), so no
        # import-time closure sees them; the runners' traced unmutated run
        # (tests/mutation/read_trace/) found each, and fails on any new one.
        pattern = self._pattern()
        pr_pattern = self._pattern("pr_pattern")
        for path in ("qa/ui-states.json", "scripts/build_current_source_browser_fixture.py", "scripts/build_ui_crawl_fixture.py",
                     "scripts/preview_system_sas_fabric.py", "tests/js/fabric_aggregate_provenance.test.js",
                     "tests/test_history_bulk_bounds.py", "tests/test_snapshot_export.py", "tests/wait_bounds.py",
                     "tests/mutation/read_trace/sitecustomize.py", "tests/mutation/read_trace/trace.cjs"):
            self.assertIsNotNone(pattern.match(path), path)
            self.assertIsNotNone(pr_pattern.match(path), path)
        # Both runners hold their traced reads to this same pattern line of
        # this workflow.
        for runner in ("run_topology_backend_mutants.py", "run_topology_frontend_mutants.cjs"):
            source = (ROOT / "tests" / "mutation" / runner).read_text(encoding="utf-8")
            for needle in ("pattern='([^']+)'$", "ci.yml", "read_trace", "the CI path filter of this job does not cover"):
                self.assertIn(needle, source, f"{runner}: {needle}")

    @unittest.skipIf(os.name == "nt", "the CI step is Bash on Linux")
    def test_the_scope_step_runs_when_a_covered_file_is_renamed_away(self) -> None:
        with tempfile.TemporaryDirectory() as scratch:
            repo = Path(scratch)
            git = ["git", "-c", "user.name=ci", "-c", "user.email=ci@example.invalid", "-c", "commit.gpgsign=false"]
            subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
            covered = repo / "tests" / "js" / "helpers" / "fabric_topology_geometry.js"
            covered.parent.mkdir(parents=True)
            covered.write_text("const geometry = 1;\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run([*git, "commit", "-q", "-m", "base"], cwd=repo, check=True)
            base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout.strip()
            # An exact rename (R100): only the destination is outside the filter.
            (repo / "docs").mkdir()
            subprocess.run(["git", "mv", str(covered), str(repo / "docs" / "retired.js")], cwd=repo, check=True)
            subprocess.run([*git, "commit", "-q", "-m", "move"], cwd=repo, check=True)
            status = subprocess.run(["git", "diff", "--name-status", "-M", f"{base}..HEAD"], cwd=repo, capture_output=True, text=True, check=True).stdout
            self.assertTrue(status.startswith("R100"), status)
            for event_name in ("push", "pull_request"):
                with self.subTest(event_name=event_name):
                    output = repo / f"output-{event_name}"
                    env = {
                        **os.environ,
                        "EVENT_NAME": event_name,
                        "BEFORE_SHA": base if event_name == "push" else "",
                        "PR_BASE_SHA": base if event_name == "pull_request" else "",
                        "GITHUB_OUTPUT": str(output),
                        "RUNNER_TEMP": scratch,
                    }
                    subprocess.run(["bash", "-c", self._step()], cwd=repo, env=env, check=True, capture_output=True, text=True)
                    with output.open(encoding="utf-8") as handle:
                        self.assertEqual(handle.read().strip(), "run=true")


if __name__ == "__main__":
    unittest.main()
