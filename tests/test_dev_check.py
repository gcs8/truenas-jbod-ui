from __future__ import annotations

import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from scripts import check_windows_portable_tests, dev_check


ROOT = Path(__file__).resolve().parents[1]
WINDOWS_NPM_SHIM = r"C:\Program Files\nodejs\npm.cmd"


class DevCheckPlanTests(unittest.TestCase):
    def test_operator_recipes_remain_in_windows_portable_plan(self) -> None:
        for mode in ("safe", "full"):
            with self.subTest(mode=mode):
                plan = dev_check.build_plan(
                    mode, platform="win32", root=ROOT, python_executable="python",
                    environment={}, find_executable=lambda _name: None,
                )
                check = next(check for check in plan.checks
                             if check.name == "Python unittest (Windows portable suite)")
                self.assertIn("tests.test_public_docs_contract", check.argv)
                self.assertFalse(any("tests.test_public_docs_contract" in skip.details
                                     for skip in plan.skips))

    def test_nonroot_cli_is_portable_without_posix_ownership_suite(self) -> None:
        check, skips = dev_check._windows_test_check(ROOT, "python")
        self.assertIn("tests.test_nonroot_cli", check.argv)
        self.assertNotIn("tests.test_nonroot_migration", check.argv)
        self.assertTrue(any("tests.test_nonroot_migration" in skip.details for skip in skips))

    @staticmethod
    def _copy_ci_contract(root: Path) -> None:
        workflow = root / ".github" / "workflows" / "ci.yml"
        workflow.parent.mkdir(parents=True)
        workflow.write_text(
            (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"),
            encoding="utf-8",
        )

    def test_posix_safe_plan_matches_source_level_ci_commands(self) -> None:
        plan = dev_check.build_plan(
            "safe",
            platform="linux",
            root=ROOT,
            python_executable="python",
            environment={},
            find_executable=lambda _name: None,
        )
        argv = [check.argv for check in plan.checks]

        self.assertIn(
            ("python", "-m", "unittest", "discover", "-s", "tests", "-p", "test_*.py", "-v"),
            argv,
        )
        self.assertIn(
            ("python", "-m", "compileall", "app", "admin_service", "history_service", "scripts", "tests"),
            argv,
        )
        self.assertIn(
            (
                "python",
                "-m",
                "ruff",
                "check",
                "app",
                "admin_service",
                "history_service",
                "scripts",
                "tests",
                "--select",
                "E4,E7,E9,F,PGH003,PGH004",
            ),
            argv,
        )
        self.assertIn(("git", "diff", "--check"), argv)
        self.assertIn(("npm", "run", "test:unit"), argv)
        self.assertIn(("python", "scripts/build_perf_baseline.py", "--check"), argv)
        self.assertNotIn(("python", "scripts/check_public_demo_artifact.py", "public-demo"), argv)
        self.assertEqual(
            [skip for skip in plan.skips if skip.name == "Prometheus alert rules"][0].reason,
            "promtool is not available; install it or set PROMTOOL_BINARY to run this gate",
        )

    def test_full_plan_is_strictly_broader_than_safe_on_posix(self) -> None:
        safe = dev_check.build_plan(
            "safe",
            platform="darwin",
            root=ROOT,
            python_executable="python3",
            environment={},
            find_executable=lambda _name: None,
        )
        full = dev_check.build_plan(
            "full",
            platform="darwin",
            root=ROOT,
            python_executable="python3",
            environment={},
            find_executable=lambda _name: None,
        )

        safe_commands = {check.argv for check in safe.checks}
        full_commands = {check.argv for check in full.checks}

        self.assertLess(safe_commands, full_commands)
        self.assertEqual(
            full_commands - safe_commands,
            {("python3", "scripts/check_public_demo_artifact.py", "public-demo")},
        )
        self.assertFalse(any(skip.name.startswith("Windows exclusion:") for skip in full.skips))

    def test_performance_baseline_runs_on_posix_and_is_explicitly_skipped_on_windows(self) -> None:
        posix = dev_check.build_plan(
            "safe",
            platform="linux",
            root=ROOT,
            python_executable="python",
            environment={},
            find_executable=lambda _name: None,
        )
        checks = [check for check in posix.checks if check.name == "Performance baseline"]
        self.assertEqual(len(checks), 1)
        self.assertEqual(
            checks[0].argv,
            ("python", "scripts/build_perf_baseline.py", "--check"),
        )
        self.assertEqual(checks[0].ci_gate, "performance-baseline")

        windows = dev_check.build_plan(
            "full",
            platform="win32",
            root=ROOT,
            python_executable="python",
            environment={},
            find_executable=lambda _name: None,
        )
        self.assertFalse(any(check.name == "Performance baseline" for check in windows.checks))
        skips = [skip for skip in windows.skips if skip.name == "Performance baseline"]
        self.assertEqual(len(skips), 1)
        self.assertIn("POSIX directory-descriptor", skips[0].reason)
        self.assertEqual(skips[0].ci_gate, "performance-baseline")

        self.assertIn("performance-baseline", dev_check.read_ci_source_gate_contract(ROOT))

    def test_javascript_syntax_plan_covers_fixed_assets_and_all_qa_specs_dynamically(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            self._copy_ci_contract(root)
            (root / "qa").mkdir()
            for relative in ("qa/z-last.spec.js", "qa/a-first.spec.js"):
                (root / relative).write_text("// fixture\n", encoding="utf-8")

            plan = dev_check.build_plan(
                "safe",
                platform="linux",
                root=root,
                python_executable="python",
                environment={},
                find_executable=lambda _name: None,
            )

        node_argv = [check.argv for check in plan.checks if check.argv[:2] == ("node", "--check")]
        self.assertEqual(
            node_argv,
            [
                ("node", "--check", "app/static/app.js"),
                ("node", "--check", "app/static/app_inventory_age.js"),
                ("node", "--check", "app/static/app_smart_formatters.js"),
                ("node", "--check", "app/static/app_storage_view_tiles.js"),
                ("node", "--check", "app/static/app_history_view_helpers.js"),
                ("node", "--check", "app/static/sas_fabric_view_copy.js"),
                ("node", "--check", "app/static/sas_fabric_view.js"),
                ("node", "--check", "app/static/sas_fabric_topology_layout.js"),
                ("node", "--check", "app/static/sas_fabric_topology_ui.js"),
                ("node", "--check", "app/static/sas_fabric_topology_evidence.js"),
                ("node", "--check", "app/static/sas_fabric_topology.js"),
                ("node", "--check", "app/static/sas_fabric_transport.js"),
                ("node", "--check", "admin_service/static/admin_elements.js"),
                ("node", "--check", "admin_service/static/admin.js"),
                ("node", "--check", "admin_service/static/admin_profile_model.js"),
                ("node", "--check", "history_service/static/dashboard.js"),
                ("node", "--check", "scripts/capture_public_demo_screenshots.js"),
                ("node", "--check", "qa/a-first.spec.js"),
                ("node", "--check", "qa/z-last.spec.js"),
            ],
        )

    def test_missing_qa_specs_is_a_planning_failure(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            self._copy_ci_contract(root)
            (root / "qa").mkdir()

            with self.assertRaisesRegex(dev_check.PlanError, r"No QA spec files found under qa/\*\.spec\.js"):
                dev_check.build_plan(
                    "safe",
                    platform="linux",
                    root=root,
                    python_executable="python",
                    environment={},
                    find_executable=lambda _name: None,
                )

    def test_promtool_binary_environment_override_is_used(self) -> None:
        binary = "/opt/prometheus/promtool"
        plan = dev_check.build_plan(
            "safe",
            platform="linux",
            root=ROOT,
            python_executable="python",
            environment={"PROMTOOL_BINARY": binary},
            find_executable=lambda name: binary if name == binary else None,
        )

        self.assertIn(
            (
                binary,
                "check",
                "rules",
                "prometheus/rules/truenas-jbod-ui-alerts-v1.yml",
            ),
            [check.argv for check in plan.checks],
        )
        self.assertFalse(any(skip.name == "Prometheus alert rules" for skip in plan.skips))

    def test_windows_plan_uses_only_centrally_classified_portable_suites(self) -> None:
        plan = dev_check.build_plan(
            "full",
            platform="win32",
            root=ROOT,
            python_executable="python.exe",
            environment={},
            find_executable=lambda _name: None,
        )

        python_tests = plan.checks[0]
        self.assertEqual(python_tests.name, "Python unittest (Windows portable suite)")
        self.assertEqual(python_tests.argv[:4], ("python.exe", "-m", "unittest", "-v"))
        self.assertEqual(set(python_tests.argv[4:]), set(dev_check.WINDOWS_PORTABLE_TEST_MODULES))
        self.assertNotIn("tests.test_scheduled_backup", python_tests.argv)
        self.assertNotIn("tests.test_history_service", python_tests.argv)
        self.assertNotIn("tests.test_system_backup", python_tests.argv)
        self.assertNotIn("tests.test_esxi_host_prep", python_tests.argv)

        exclusion_skips = [skip for skip in plan.skips if skip.name.startswith("Windows exclusion:")]
        self.assertEqual(len(exclusion_skips), len(dev_check.WINDOWS_EXCLUSIONS))
        rendered = "\n".join(f"{skip.name}: {skip.reason}" for skip in exclusion_skips)
        listed = "\n".join(module for skip in exclusion_skips for module in skip.details)
        for exclusion in dev_check.WINDOWS_EXCLUSIONS:
            self.assertIn(exclusion.category, rendered)
            self.assertIn(exclusion.reason, rendered)
            self.assertIn(f"{len(exclusion.modules)} suites skipped", rendered)
            for module in exclusion.modules:
                self.assertNotIn(module, rendered)
                self.assertIn(module, listed)
        self.assertIn("tests.test_esxi_host_prep", listed)
        for line in rendered.splitlines():
            self.assertLess(len(line), 240, line)

    def test_runner_lists_skip_details_only_when_verbose(self) -> None:
        plan = dev_check.Plan(
            checks=(dev_check.Check("passing check", ("tool", "pass")),),
            skips=(
                dev_check.Skip(
                    "Windows exclusion: sample",
                    "2 suites skipped; need POSIX",
                    details=("tests.test_alpha", "tests.test_beta"),
                ),
            ),
        )
        runner = lambda argv, **_kwargs: subprocess.CompletedProcess(argv, 0)  # noqa: E731

        quiet = io.StringIO()
        dev_check.run_plan(plan, root=ROOT, runner=runner, output=quiet)
        self.assertIn("SKIP  Windows exclusion: sample: 2 suites skipped; need POSIX", quiet.getvalue())
        self.assertNotIn("tests.test_alpha", quiet.getvalue())
        self.assertIn("(--verbose lists the skipped suites)", quiet.getvalue())

        verbose = io.StringIO()
        dev_check.run_plan(plan, root=ROOT, runner=runner, output=verbose, verbose=True)
        self.assertIn("        tests.test_alpha\n        tests.test_beta\n", verbose.getvalue())
        self.assertNotIn("(--verbose lists the skipped suites)", verbose.getvalue())

    def test_argument_parser_documents_modes_and_verbose(self) -> None:
        parser = dev_check.build_parser()
        rendered = parser.format_help()
        self.assertIn("no Docker, network or live data", rendered)
        self.assertIn("checked-in public-demo artifact", rendered)
        self.assertTrue(parser.parse_args(["--safe", "--verbose"]).verbose)
        self.assertFalse(parser.parse_args(["--safe"]).verbose)

    def test_fcntl_import_graph_suites_are_classified_as_posix_only(self) -> None:
        exclusion = next(
            item for item in dev_check.WINDOWS_EXCLUSIONS
            if item.category == "fcntl-dependent history/backup import graph"
        )
        for module in (
            "tests.test_admin_maintenance",
            "tests.test_backup_integration",
            "tests.test_history_schema_version_gate",
            "tests.test_smart_grid_io",
        ):
            with self.subTest(module=module):
                self.assertNotIn(module, dev_check.WINDOWS_PORTABLE_TEST_MODULES)
                self.assertIn(module, exclusion.modules)

    def test_nonportable_filesystem_and_event_loop_suites_are_classified_for_windows(
        self,
    ) -> None:
        posix_exclusion = next(
            exclusion
            for exclusion in dev_check.WINDOWS_EXCLUSIONS
            if exclusion.category == "POSIX filesystem and identity semantics"
        )
        for module in (
            "tests.test_ci_contract",
            "tests.test_ghcr_release_contract",
            "tests.test_history_config_contract",
            "tests.test_mapping_store",
            "tests.test_public_demo_fixture",
            "tests.test_public_demo_provenance",
            "tests.test_settings_reload",
            "tests.test_ssh_probe",
            "tests.test_startup_migration_recovery",
            "tests.test_startup_writability",
            "tests.test_ui_health_and_admin_probe",
            "tests.test_upgrade_notice",
        ):
            with self.subTest(module=module):
                self.assertNotIn(module, dev_check.WINDOWS_PORTABLE_TEST_MODULES)
                self.assertIn(module, posix_exclusion.modules)

        timing_exclusion = next(
            exclusion
            for exclusion in dev_check.WINDOWS_EXCLUSIONS
            if exclusion.category == "Windows event-loop timing"
        )
        for module in (
            "tests.test_ssh_session_reuse",
            "tests.test_truenas_ws",
            "tests.test_truenas_ws_jsonrpc",
        ):
            with self.subTest(module=module):
                self.assertNotIn(module, dev_check.WINDOWS_PORTABLE_TEST_MODULES)
                self.assertIn(module, timing_exclusion.modules)

    def test_bash_ci_contract_has_a_named_windows_tooling_exclusion(self) -> None:
        bash_exclusions = [
            exclusion
            for exclusion in dev_check.WINDOWS_EXCLUSIONS
            if exclusion.category == "Bash syntax tooling"
        ]
        self.assertEqual(len(bash_exclusions), 1)
        bash_exclusion = bash_exclusions[0]
        self.assertNotIn(
            "tests.test_bash_ci_contract",
            dev_check.WINDOWS_PORTABLE_TEST_MODULES,
        )
        self.assertEqual(
            bash_exclusion.modules,
            ("tests.test_bash_ci_contract",),
        )

    def test_every_tracked_test_is_classified_for_windows(self) -> None:
        discovered = {
            f"tests.{path.stem}"
            for path in (ROOT / "tests").glob("test_*.py")
        }
        excluded = {
            module
            for exclusion in dev_check.WINDOWS_EXCLUSIONS
            for module in exclusion.modules
        }

        self.assertEqual(discovered, set(dev_check.WINDOWS_PORTABLE_TEST_MODULES) | excluded)
        self.assertEqual(set(dev_check.WINDOWS_PORTABLE_TEST_MODULES) & excluded, set())

    def test_the_windows_list_check_finds_a_test_that_needs_fcntl(self) -> None:
        # #2105: one module failed at import, another only inside a test.
        head = "import unittest\n"
        body = "class T(unittest.TestCase):\n    def test_a(self):\n        {}\n"
        modules = {
            "sample_at_import": (head + "import fcntl\n" + body.format("pass"), "fcntl"),
            "sample_in_a_test": (head + body.format("import fcntl"), "fcntl"),
            "sample_flag": ("import os\nFLAG = os.O_DIRECTORY\n" + head + body.format("pass"), "O_DIRECTORY"),
            "sample_empty": (head, "ran no test|NO TESTS RAN"),
            "sample_portable": (head + body.format("pass"), ""),
        }
        with tempfile.TemporaryDirectory() as raw_root:
            for name, (source, problem) in modules.items():
                (Path(raw_root) / f"{name}.py").write_text(source, encoding="utf-8")
                with self.subTest(module=name):
                    count, found = check_windows_portable_tests.run_module(name, Path(raw_root))
                    if problem:
                        self.assertRegex(found, problem)
                    else:
                        self.assertEqual((count, found), (1, ""))
            with mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(check_windows_portable_tests.check(tuple(modules), jobs=2, root=Path(raw_root)), 1)
                self.assertEqual(check_windows_portable_tests.check(("sample_portable",), jobs=1, root=Path(raw_root)), 0)

    def test_windows_plan_fails_closed_when_test_classification_drifts(self) -> None:
        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            self._copy_ci_contract(root)
            (root / "qa").mkdir()
            (root / "qa/smoke.spec.js").write_text("// fixture\n", encoding="utf-8")
            (root / "tests").mkdir()
            (root / "tests/test_new_contract.py").write_text("", encoding="utf-8")

            with self.assertRaisesRegex(dev_check.PlanError, "Windows test classification is stale"):
                dev_check.build_plan(
                    "full",
                    platform="win32",
                    root=root,
                    python_executable="python.exe",
                    environment={},
                    find_executable=lambda _name: None,
                )

    def test_wrapper_gate_set_exactly_matches_ci_source_gate_contract(self) -> None:
        plan = dev_check.build_plan(
            "safe",
            platform="linux",
            root=ROOT,
            python_executable="python",
            environment={"PROMTOOL_BINARY": "promtool"},
            find_executable=lambda name: name,
        )

        self.assertEqual(
            dev_check.planned_ci_source_gates(plan),
            dev_check.read_ci_source_gate_contract(ROOT),
        )
        self.assertEqual(
            dev_check.planned_ci_source_gates(plan),
            dev_check.CI_SOURCE_GATES,
        )

    def test_ci_source_gate_contract_fails_closed_on_addition_or_removal(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        marker = "# dev-check-source-gate: python-unittest"
        self.assertIn(marker, workflow)

        for mutated in (
            workflow.replace(marker, "", 1),
            workflow + "\n# dev-check-source-gate: unexpected-new-gate\n",
        ):
            with self.subTest(mutation=mutated[-80:]), tempfile.TemporaryDirectory() as raw_root:
                root = Path(raw_root)
                (root / ".github/workflows").mkdir(parents=True)
                (root / ".github/workflows/ci.yml").write_text(mutated, encoding="utf-8")

                with self.assertRaisesRegex(dev_check.PlanError, "CI source gate contract drift"):
                    dev_check.validate_ci_source_gate_contract(root)

    def test_ci_source_gate_contract_rejects_duplicate_marker_occurrence(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        marker = "# dev-check-source-gate: diff-hygiene"
        mutated = f"{workflow}\n{marker}\n"

        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            (root / ".github/workflows").mkdir(parents=True)
            (root / ".github/workflows/ci.yml").write_text(mutated, encoding="utf-8")

            with self.assertRaisesRegex(dev_check.PlanError, "CI source gate marker is duplicated"):
                dev_check.validate_ci_source_gate_contract(root)

    def test_ci_source_gate_contract_rejects_marker_detached_from_executable_step(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        marker = "# dev-check-source-gate: diff-hygiene"
        indented_marker = f"      {marker}"
        self.assertEqual(workflow.count(indented_marker), 1)
        workflow_without_marker = workflow.replace(f"{indented_marker}\n", "", 1)
        mutated = f"{marker}\n{workflow_without_marker}"

        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            (root / ".github/workflows").mkdir(parents=True)
            (root / ".github/workflows/ci.yml").write_text(mutated, encoding="utf-8")

            with self.assertRaisesRegex(
                dev_check.PlanError,
                "CI source gate marker is not attached to an executable workflow step",
            ):
                dev_check.validate_ci_source_gate_contract(root)

    def test_ci_source_gate_contract_rejects_marker_on_the_wrong_executable_step(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        marker = "      # dev-check-source-gate: diff-hygiene"
        unrelated_step = "      - name: Confirm checkout stayed clean"
        self.assertEqual(workflow.count(marker), 1)
        self.assertEqual(workflow.count(unrelated_step), 1)
        without_marker = workflow.replace(f"{marker}\n", "", 1)
        mutated = without_marker.replace(
            unrelated_step,
            f"{marker}\n{unrelated_step}",
            1,
        )

        with tempfile.TemporaryDirectory() as raw_root:
            root = Path(raw_root)
            (root / ".github/workflows").mkdir(parents=True)
            (root / ".github/workflows/ci.yml").write_text(mutated, encoding="utf-8")

            with self.assertRaisesRegex(
                dev_check.PlanError,
                "CI source gate marker guards the wrong workflow step",
            ):
                dev_check.validate_ci_source_gate_contract(root)

    def test_ci_source_gate_contract_rejects_command_drift_for_every_gate(self) -> None:
        workflow = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        mutations = {
            "diff-hygiene": (
                'git diff --check "${PR_BASE_SHA}...HEAD"',
                'git diff --stat "${PR_BASE_SHA}...HEAD"',
            ),
            "prometheus-rules": (
                "promtool check rules prometheus/rules/truenas-jbod-ui-alerts-v1.yml",
                "promtool check rules prometheus/rules/*.yml",
            ),
            "python-compileall": (
                "python -m compileall app admin_service history_service scripts tests",
                "python -m compileall app",
            ),
            "performance-baseline/python-unittest": (
                'python scripts/run_test_shard.py run --shard "${{ matrix.shard }}" --results-dir shard-results',
                "python -m unittest tests.test_perf_budgets -v",
            ),
            "bounded-ruff": (
                "ruff check app admin_service history_service scripts tests --select E4,E7,E9,F,PGH003,PGH004",
                "ruff check app --select E4",
            ),
            "javascript-syntax": (
                "node --check history_service/static/dashboard.js",
                "node --check app/static/app.js",
            ),
            "javascript-unit-tests": (
                "npm run test:unit",
                "npm test",
            ),
        }

        for gate, (original, replacement) in mutations.items():
            with self.subTest(gate=gate), tempfile.TemporaryDirectory() as raw_root:
                self.assertEqual(workflow.count(original), 1)
                root = Path(raw_root)
                (root / ".github/workflows").mkdir(parents=True)
                (root / ".github/workflows/ci.yml").write_text(
                    workflow.replace(original, replacement, 1),
                    encoding="utf-8",
                )

                with self.assertRaisesRegex(
                    dev_check.PlanError,
                    "CI source gate command drift",
                ):
                    dev_check.validate_ci_source_gate_contract(root)

        self.assertEqual(
            frozenset(dev_check.CI_SOURCE_GATE_WORKFLOW_COMMANDS),
            dev_check.CI_SOURCE_GATES,
        )

    def test_planned_source_gate_contract_rejects_local_command_drift(self) -> None:
        plan = dev_check.build_plan(
            "safe",
            platform="linux",
            root=ROOT,
            python_executable="python",
            environment={"PROMTOOL_BINARY": "promtool"},
            find_executable=lambda name: name,
        )
        mutated_checks = tuple(
            dev_check.Check(
                check.name,
                ("python", "-m", "ruff", "check", "app", "--select", "E4"),
                missing_tool=check.missing_tool,
                ci_gate=check.ci_gate,
            )
            if check.ci_gate == "bounded-ruff"
            else check
            for check in plan.checks
        )

        with self.assertRaisesRegex(
            dev_check.PlanError,
            "Local source gate command drift: bounded-ruff",
        ):
            dev_check.validate_planned_ci_source_gate_commands(
                dev_check.Plan(mutated_checks, plan.skips),
                root=ROOT,
                platform="linux",
            )

    def test_contributing_names_wrapper_as_tier_one_authority_on_posix_and_windows(self) -> None:
        contributing = (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")

        self.assertIn("authoritative Tier 1 source-validation entrypoint", contributing)
        self.assertIn("python scripts/dev_check.py --safe", contributing)
        self.assertIn(r".\.venv\Scripts\python.exe scripts\dev_check.py --safe", contributing)
        self.assertIn("Raw command reference", contributing)
        self.assertIn("SKIP", contributing)

    def test_release_checklist_uses_truthful_platform_aware_full_gate(self) -> None:
        checklist = (ROOT / "docs/RELEASE_CHECKLIST.md").read_text(encoding="utf-8")

        self.assertIn("python scripts/dev_check.py --full", checklist)
        self.assertIn(r".\.venv\Scripts\python.exe scripts\dev_check.py --full", checklist)
        self.assertIn("Windows portable suite", checklist)
        self.assertIn("record every named `SKIP`", checklist)
        self.assertIn("does not claim POSIX `fcntl`", checklist)


class DevCheckExecutionTests(unittest.TestCase):
    def test_runner_aggregates_failures_and_prints_named_summary(self) -> None:
        plan = dev_check.Plan(
            checks=(
                dev_check.Check("passing check", ("tool", "pass")),
                dev_check.Check("failing check", ("tool", "fail")),
                dev_check.Check("later check", ("tool", "later")),
            ),
            skips=(dev_check.Skip("optional check", "tool unavailable"),),
        )
        calls: list[tuple[tuple[str, ...], dict[str, object]]] = []

        def runner(argv: tuple[str, ...], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
            calls.append((argv, kwargs))
            return subprocess.CompletedProcess(argv, 7 if argv[-1] == "fail" else 0)

        output = io.StringIO()
        result = dev_check.run_plan(plan, root=ROOT, runner=runner, output=output)

        self.assertEqual(result, 1)
        self.assertEqual([argv for argv, _kwargs in calls], [check.argv for check in plan.checks])
        self.assertTrue(all(kwargs["cwd"] == ROOT for _argv, kwargs in calls))
        self.assertTrue(all(kwargs["check"] is False for _argv, kwargs in calls))
        self.assertTrue(all(kwargs["shell"] is False for _argv, kwargs in calls))
        summary = output.getvalue()
        self.assertIn("PASS  passing check", summary)
        self.assertIn("FAIL  failing check (exit 7)", summary)
        self.assertIn("PASS  later check", summary)
        self.assertIn("SKIP  optional check: tool unavailable", summary)
        self.assertIn("FINAL: FAIL", summary)

    def test_runner_returns_success_when_checks_pass_and_skips_are_explicit(self) -> None:
        plan = dev_check.Plan(
            checks=(dev_check.Check("passing check", ("tool", "pass")),),
            skips=(dev_check.Skip("optional check", "not installed"),),
        )
        output = io.StringIO()

        result = dev_check.run_plan(
            plan,
            root=ROOT,
            runner=lambda argv, **_kwargs: subprocess.CompletedProcess(argv, 0),
            output=output,
        )

        self.assertEqual(result, 0)
        self.assertIn("FINAL: PASS", output.getvalue())
        self.assertIn("SKIP  optional check: not installed", output.getvalue())

    def test_argument_parser_requires_exactly_one_explicit_mode(self) -> None:
        parser = dev_check.build_parser()

        with self.assertRaises(SystemExit):
            parser.parse_args([])
        with self.assertRaises(SystemExit):
            parser.parse_args(["--safe", "--full"])
        self.assertEqual(parser.parse_args(["--safe"]).mode, "safe")
        self.assertEqual(parser.parse_args(["--full"]).mode, "full")


class DevCheckToolResolutionTests(unittest.TestCase):
    def _named_check(self, plan: dev_check.Plan, name: str) -> dev_check.Check:
        matches = [check for check in plan.checks if check.name == name]
        self.assertEqual(len(matches), 1, f"expected exactly one {name!r} check")
        return matches[0]

    def test_npm_is_resolved_through_the_executable_finder(self) -> None:
        plan = dev_check.build_plan(
            "safe",
            platform="win32",
            root=ROOT,
            python_executable="python.exe",
            environment={},
            find_executable=lambda name: WINDOWS_NPM_SHIM if name == "npm" else None,
        )

        check = self._named_check(plan, "JavaScript unit tests")
        self.assertEqual(check.argv, (WINDOWS_NPM_SHIM, "run", "test:unit"))
        self.assertIsNone(check.missing_tool)

    def test_windows_falls_back_to_the_cmd_shim_when_the_bare_name_is_unresolvable(self) -> None:
        plan = dev_check.build_plan(
            "safe",
            platform="win32",
            root=ROOT,
            python_executable="python.exe",
            environment={},
            find_executable=lambda name: WINDOWS_NPM_SHIM if name == "npm.cmd" else None,
        )

        check = self._named_check(plan, "JavaScript unit tests")
        self.assertEqual(check.argv, (WINDOWS_NPM_SHIM, "run", "test:unit"))
        self.assertIsNone(check.missing_tool)

    def test_default_executable_finder_is_shutil_which(self) -> None:
        with mock.patch.object(dev_check.shutil, "which", side_effect=lambda name: f"/resolved/{name}") as which:
            plan = dev_check.build_plan(
                "safe",
                platform="linux",
                root=ROOT,
                python_executable="python",
                environment={},
            )

        self.assertIn("npm", [call.args[0] for call in which.call_args_list])
        self.assertEqual(
            self._named_check(plan, "JavaScript unit tests").argv,
            ("/resolved/npm", "run", "test:unit"),
        )

    def test_unresolvable_tool_becomes_a_named_failing_check_not_an_exception(self) -> None:
        plan = dev_check.build_plan(
            "safe",
            platform="linux",
            root=ROOT,
            python_executable="python",
            environment={},
            find_executable=lambda _name: None,
        )

        check = self._named_check(plan, "JavaScript unit tests")
        self.assertEqual(check.missing_tool, "npm")
        self.assertEqual(check.argv, ("npm", "run", "test:unit"))

        def runner(argv: tuple[str, ...], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
            raise AssertionError(f"unresolvable tool must not be dispatched: {argv}")

        output = io.StringIO()
        result = dev_check.run_plan(
            dev_check.Plan(checks=(check,)),
            root=ROOT,
            runner=runner,
            output=output,
        )

        summary = output.getvalue()
        self.assertEqual(result, 1)
        self.assertIn("FAIL  JavaScript unit tests: tool not found: npm", summary)
        self.assertNotIn("Traceback", summary)
        self.assertIn("FINAL: FAIL", summary)


if __name__ == "__main__":
    unittest.main()
