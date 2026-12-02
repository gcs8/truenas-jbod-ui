from __future__ import annotations

import os
import stat
import tempfile
import unittest
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import yaml

from admin_service.config import get_admin_settings
from app.config import ENV_OVERRIDES as APP_ENV_OVERRIDES
from app.config import AppConfig, SystemConfig, build_unknown_config_key_warnings, get_settings, save_runtime_behavior_overrides
from app.config_errors import ConfigurationError
from app.read_ui_auth_config import load_read_ui_auth_settings
from history_service.config import get_history_settings

ROOT = Path(__file__).resolve().parents[1]




def _clear_loader_caches() -> None:
    get_settings.cache_clear()
    get_admin_settings.cache_clear()
    get_history_settings.cache_clear()


class _LoaderTestCase(unittest.TestCase):
    def setUp(self) -> None:
        _clear_loader_caches()

    def tearDown(self) -> None:
        _clear_loader_caches()

    @contextmanager
    def main_ui_environment(self, env: dict[str, str], yaml_text: str | None = None) -> Iterator[Path]:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "config" / "config.yaml"
            config_path.parent.mkdir(parents=True)
            if yaml_text is not None:
                config_path.write_text(yaml_text, encoding="utf-8")
            with patch.dict(os.environ, {"APP_CONFIG_PATH": config_path.as_posix(), **env}, clear=True):
                _clear_loader_caches()
                yield config_path
            _clear_loader_caches()

    @contextmanager
    def history_environment(self, env: dict[str, str]) -> Iterator[Path]:
        with tempfile.TemporaryDirectory() as temp_dir:
            history_dir = Path(temp_dir) / "history"
            with patch.dict(
                os.environ,
                {"HISTORY_SQLITE_PATH": (history_dir / "history.db").as_posix(), **env},
                clear=True,
            ):
                _clear_loader_caches()
                yield history_dir
            _clear_loader_caches()


class SystemViewOrderConfigTests(unittest.TestCase):
    def test_view_order_is_normalized_deduplicated_and_bounded(self) -> None:
        raw_order = [
            " view:boot ",
            "enclosure:enc-a",
            "view:boot",
            "invalid",
            "view:",
            *[f"view:synthetic-{index}" for index in range(200)],
        ]

        system = SystemConfig(view_order=raw_order)

        self.assertEqual(system.view_order[:2], ["view:boot", "enclosure:enc-a"])
        self.assertNotIn("invalid", system.view_order)
        self.assertNotIn("view:", system.view_order)
        self.assertEqual(len(system.view_order), 128)


class SettingsAcquisitionTests(_LoaderTestCase):
    def test_captured_loader_honors_configured_runtime_overrides_path(self) -> None:
        from app.config import load_settings

        with self.main_ui_environment({}, "app: {}\n") as config:
            custom_overrides = config.parent / "custom-runtime-overrides.yaml"
            profile = config.parent / "profiles.yaml"
            captured_config = yaml.safe_dump(
                {"paths": {"runtime_overrides_file": str(custom_overrides)}}
            ).encode()
            captured_overrides = b"app: {refresh_interval_seconds: 47}\n"
            seen = []

            def read_yaml(path):
                seen.append(path)
                return path.read_bytes() if path.exists() else None

            settings = load_settings(
                create_directories=False,
                read_yaml_file=read_yaml,
                captured_files={
                    config.absolute(): captured_config,
                    custom_overrides.absolute(): captured_overrides,
                },
            )

            self.assertEqual(settings.paths.runtime_overrides_file, str(custom_overrides))
            self.assertEqual(settings.app.refresh_interval_seconds, 47)
            self.assertEqual(seen, [profile])

    def test_captured_yaml_wins_while_uncaptured_paths_use_the_admitted_reader(self) -> None:
        from app.config import load_settings

        with self.main_ui_environment({}, "app: {refresh_interval_seconds: 12}\n") as config:
            runtime = config.parent / "runtime-overrides.yaml"
            profile = config.parent / "profiles.yaml"
            runtime.write_text("app: {snapshot_cache_ttl_seconds: 33}\n", encoding="utf-8")
            profile.write_text("profiles: []\n", encoding="utf-8")
            captured_config = b"app: {refresh_interval_seconds: 47}\n"
            seen = []

            def read_yaml(path):
                seen.append(path)
                return path.read_bytes() if path.exists() else None

            settings = load_settings(
                create_directories=False,
                read_yaml_file=read_yaml,
                captured_files={config.absolute(): captured_config, runtime.absolute(): None},
            )
            self.assertEqual(settings.app.refresh_interval_seconds, 47)
            self.assertEqual(settings.app.snapshot_cache_ttl_seconds, 10)
            self.assertEqual(seen, [profile])
            self.assertFalse(Path(settings.paths.mapping_file).parent.exists())

            seen.clear()
            settings = load_settings(
                create_directories=False,
                read_yaml_file=read_yaml,
                captured_files={config.absolute(): captured_config},
            )
            self.assertEqual(settings.app.snapshot_cache_ttl_seconds, 33)
            self.assertEqual(seen, [runtime, profile])

    def test_readonly_loader_uses_one_reader_for_all_yaml_without_changing_cache(self) -> None:
        from app.config import load_settings

        with self.main_ui_environment({"APP_REFRESH_INTERVAL": "51"}, "app: {refresh_interval_seconds: 32}\n") as config:
            runtime = config.parent / "runtime-overrides.yaml"
            profile = config.parent / "profiles.yaml"
            runtime.write_text("app: {refresh_interval_seconds: 42}\n", encoding="utf-8")
            profile.write_text("profiles: []\n", encoding="utf-8")
            seen = []

            def read_yaml(path):
                seen.append(path)
                return path.read_bytes() if path.exists() else None

            settings = load_settings(create_directories=False, read_yaml_file=read_yaml)
            self.assertEqual(seen, [config, runtime, profile])
            self.assertEqual(settings.app.refresh_interval_seconds, 51)
            self.assertFalse(Path(settings.paths.mapping_file).parent.exists())
            self.assertFalse(Path(settings.paths.log_file).parent.exists())
            cached = get_settings()
            self.assertTrue(Path(cached.paths.mapping_file).parent.is_dir())
            self.assertTrue(Path(cached.paths.log_file).parent.is_dir())
            self.assertEqual(cached.model_dump(), settings.model_dump())
            runtime.write_text("app: {snapshot_cache_ttl_seconds: 35}\n", encoding="utf-8")
            fresh = load_settings(create_directories=False, read_yaml_file=read_yaml)
            self.assertEqual(fresh.app.snapshot_cache_ttl_seconds, 35)
            self.assertIs(get_settings(), cached)
            get_settings.cache_clear()
            self.assertEqual(get_settings().app.snapshot_cache_ttl_seconds, 35)

    def test_readonly_loader_reader_covers_running_and_pending_profiles(self) -> None:
        from app.config import load_settings

        with self.main_ui_environment({}, "profiles: []\n") as config:
            running_path = config.parent / "profiles.yaml"
            running_path.write_text("profiles: []\n", encoding="utf-8")
            running = get_settings()
            pending_path = config.parent / "pending" / "profiles.txt"
            config.write_text(yaml.safe_dump({"paths": {"profile_file": str(pending_path)}}), encoding="utf-8")
            seen = []

            def read_yaml(path):
                seen.append(path)
                if path == pending_path:
                    return b"profiles: []\n"
                return path.read_bytes() if path.exists() else None

            loaded = load_settings(running_restart_only=running, create_directories=False,
                                   read_yaml_file=read_yaml)
            self.assertEqual(seen, [config, config.parent / "runtime-overrides.yaml", running_path, pending_path])
            self.assertEqual(loaded.paths.profile_file, str(pending_path))
            self.assertFalse(pending_path.parent.exists())
            self.assertIs(get_settings(), running)


class BlankAndTextValueTests(_LoaderTestCase):
    def test_blank_main_ui_values_are_unset(self) -> None:
        env = {
            "APP_REFRESH_INTERVAL": "",
            "TRUENAS_TLS_CA_BUNDLE_PATH": "",
            "SSH_EXTRA_HOSTS_JSON": "   ",
            "APP_PUBLIC_ORIGIN": "",
        }
        with self.main_ui_environment(env):
            settings = get_settings()

        self.assertEqual(settings.app.refresh_interval_seconds, 30)
        self.assertIsNone(settings.truenas.tls_ca_bundle_path)
        self.assertEqual(settings.ssh.extra_hosts, [])
        self.assertIsNone(settings.app.public_origin)

    def test_text_values_stay_text(self) -> None:
        env = {"TRUENAS_HOST": "1234", "TRUENAS_API_USER": "null", "TRUENAS_PLATFORM": " scale "}
        with self.main_ui_environment(env):
            settings = get_settings()

        self.assertEqual(settings.truenas.host, "1234")
        self.assertEqual(settings.truenas.api_user, "null")
        self.assertEqual(settings.truenas.platform, "scale")

    def test_blank_legacy_cache_ttl_does_not_claim_the_other_windows(self) -> None:
        with self.main_ui_environment({"APP_CACHE_TTL": ""}):
            settings = get_settings()

        self.assertEqual(settings.app.snapshot_cache_ttl_seconds, 10)
        self.assertEqual(settings.app.source_bundle_cache_ttl_seconds, 60)

    def test_blank_credential_lines_keep_the_config_yaml_values(self) -> None:
        yaml_text = (
            "truenas:\n"
            "  api_key: yaml-api-key\n"
            "  api_user: yaml-api-user\n"
            "ssh:\n"
            "  user: yaml-ssh-user\n"
            "  password: yaml-ssh-password\n"
        )
        env = {
            "TRUENAS_API_KEY": "",
            "TRUENAS_API_USER": "",
            "SSH_USER": "",
            "SSH_PASSWORD": "",
        }
        with self.main_ui_environment(env, yaml_text):
            settings = get_settings()

        self.assertEqual(settings.truenas.api_key, "yaml-api-key")
        self.assertEqual(settings.truenas.api_user, "yaml-api-user")
        self.assertEqual(settings.ssh.user, "yaml-ssh-user")
        self.assertEqual(settings.ssh.password, "yaml-ssh-password")

    def test_set_credential_lines_still_override_config_yaml(self) -> None:
        yaml_text = "truenas:\n  api_key: yaml-api-key\n"
        with self.main_ui_environment({"TRUENAS_API_KEY": "env-api-key"}, yaml_text):
            settings = get_settings()

        self.assertEqual(settings.truenas.api_key, "env-api-key")


@unittest.skipIf(os.name == "nt", "POSIX file modes")
class RuntimeOverridesFileModeTests(_LoaderTestCase):
    def _save(self, existing_mode: int | None) -> tuple[int, object]:
        with self.main_ui_environment({}, "app: {}\n"):
            settings = get_settings()
            overrides_path = Path(settings.paths.runtime_overrides_file)
            if existing_mode is not None:
                overrides_path.parent.mkdir(parents=True, exist_ok=True)
                overrides_path.write_text("app: {}\n", encoding="utf-8")
                overrides_path.chmod(existing_mode)
            save_runtime_behavior_overrides(settings, {"refresh_interval_seconds": 45})
            saved = yaml.safe_load(overrides_path.read_text(encoding="utf-8"))
            return stat.S_IMODE(overrides_path.stat().st_mode), saved

    def test_a_new_runtime_overrides_file_is_owner_only(self) -> None:
        mode, saved = self._save(None)

        self.assertEqual(mode, 0o600)
        self.assertEqual(saved, {"app": {"refresh_interval_seconds": 45}})

    def test_a_saved_runtime_overrides_file_keeps_its_mode(self) -> None:
        mode, saved = self._save(0o640)

        self.assertEqual(mode, 0o640)
        self.assertEqual(saved, {"app": {"refresh_interval_seconds": 45}})


class LogLevelValidationTests(_LoaderTestCase):
    def test_invalid_yaml_log_level_is_rejected_before_startup(self) -> None:
        with self.main_ui_environment({}, 'app:\n  log_level: "not-a-log-level"\n'):
            with self.assertRaises(ConfigurationError) as captured:
                get_settings()
        self.assertIn("app.log_level", str(captured.exception))
        self.assertNotIn("not-a-log-level", str(captured.exception))

    def test_invalid_environment_log_level_is_rejected_before_startup(self) -> None:
        with self.main_ui_environment({"APP_LOG_LEVEL": "null"}):
            with self.assertRaises(ConfigurationError) as captured:
                get_settings()
        self.assertIn("APP_LOG_LEVEL in .env", str(captured.exception))
        self.assertNotIn("null", str(captured.exception))

    def test_standard_names_aliases_case_and_environment_precedence(self) -> None:
        import logging

        for name in ("NOTSET", "DEBUG", "INFO", "WARN", "WARNING", "ERROR", "FATAL", "CRITICAL"):
            for value in (name, name.lower(), name.title()):
                for env in ({}, {"APP_LOG_LEVEL": value}):
                    with self.subTest(value=value, env=bool(env)):
                        yaml_value = "invalid-but-env-wins" if env else value
                        with self.main_ui_environment(env, yaml.safe_dump({"app": {"log_level": yaml_value}})):
                            settings = get_settings()
                        self.assertEqual(settings.app.log_level.upper(), name)
                        logging.Logger("synthetic-level-check").setLevel(settings.app.log_level.upper())


class PlainConfigurationErrorTests(_LoaderTestCase):
    def test_bad_admin_integer_names_the_variable_and_exits_non_zero(self) -> None:
        with (
            patch.dict(os.environ, {"ADMIN_AUTO_STOP_SECONDS": "3600.0"}, clear=True),
            self.assertRaises(ConfigurationError) as captured,
        ):
            get_admin_settings()

        # A ValueError, so every fail-closed caller that expects a rejected setting still sees one.
        self.assertIsInstance(captured.exception, ValueError)
        self.assertIsNone(captured.exception.__cause__)
        self.assertTrue(captured.exception.__suppress_context__)
        self.assertEqual(
            str(captured.exception),
            "Configuration error: ADMIN_AUTO_STOP_SECONDS in .env must be a whole number of seconds "
            "(0 disables auto-stop).",
        )
        self.assertNotIn("pydantic", str(captured.exception))

    def test_bad_admin_choice_lists_the_allowed_values(self) -> None:
        with (
            patch.dict(os.environ, {"ADMIN_AUTH_MODE": "token"}, clear=True),
            self.assertRaises(ConfigurationError) as captured,
        ):
            get_admin_settings()

        self.assertEqual(
            str(captured.exception),
            "Configuration error: ADMIN_AUTH_MODE in .env must be one of network, basic.",
        )

    def test_bad_main_ui_integer_names_the_variable(self) -> None:
        with (
            self.main_ui_environment({"APP_REFRESH_INTERVAL": "30s"}),
            self.assertRaises(ConfigurationError) as captured,
        ):
            get_settings()

        self.assertEqual(
            str(captured.exception),
            "Configuration error: APP_REFRESH_INTERVAL in .env must be a whole number.",
        )

    def test_bad_yaml_choice_names_the_key_path_and_file(self) -> None:
        yaml_text = "systems:\n  - id: primary\n    truenas:\n      platform: freenas\n"
        with (
            self.main_ui_environment({}, yaml_text) as config_path,
            self.assertRaises(ConfigurationError) as captured,
        ):
            get_settings()

        self.assertEqual(
            str(captured.exception),
            f"Configuration error: systems[0].truenas.platform in {Path(config_path)} must be one of "
            "core, scale, linux, quantastor, esxi, ipmi, proxmox.",
        )
        self.assertNotIn("errors.pydantic.dev", str(captured.exception))

    def test_read_ui_auth_error_is_plain(self) -> None:
        with (
            patch.dict(os.environ, {"ADMIN_AUTH_MODE": "basic"}, clear=True),
            self.assertRaises(ConfigurationError) as captured,
        ):
            load_read_ui_auth_settings()

        self.assertEqual(
            str(captured.exception),
            "Configuration error: ADMIN_AUTH_MODE=basic requires non-empty ADMIN_AUTH_USERNAME and "
            "ADMIN_AUTH_PASSWORD.",
        )


class HistoryBindTests(_LoaderTestCase):
    EXPECTED = (
        "Configuration error: HISTORY_BIND_ADDRESS is not loopback. Set HISTORY_REFRESH_AUTH_MODE=token, "
        "HISTORY_REFRESH_TOKEN (or _FILE) and HISTORY_PUBLIC_ORIGIN, or set it back to 127.0.0.1."
    )

    def test_non_loopback_published_bind_names_the_fix(self) -> None:
        with (
            self.history_environment({"HISTORY_PUBLISHED_BIND_ADDRESS": "0.0.0.0"}),
            self.assertRaises(ConfigurationError) as captured,
        ):
            get_history_settings()

        self.assertEqual(str(captured.exception), self.EXPECTED)

class UnknownConfigKeyTests(_LoaderTestCase):
    YAML = (
        "unknown_top: 1\n"
        "truenas:\n"
        "  host: https://truenas.example.test\n"
        "  bogus_field: 1\n"
        "systems:\n"
        "  - id: primary\n"
        "    truenas:\n"
        "      verfiy_ssl: true\n"
    )

    def test_unknown_keys_warn_at_load_and_reach_the_admin_banner(self) -> None:
        with self.main_ui_environment({}, self.YAML), self.assertLogs("app.config", level="WARNING") as logs:
            settings = get_settings()
            warnings = build_unknown_config_key_warnings(settings)

        self.assertEqual(
            logs.output,
            [
                "WARNING:app.config:config.yaml: unknown key `unknown_top` is ignored.",
                "WARNING:app.config:config.yaml: unknown key `truenas.bogus_field` is ignored.",
                "WARNING:app.config:config.yaml: unknown key `systems[0].truenas.verfiy_ssl` is ignored; "
                "did you mean `systems[0].truenas.verify_ssl`?",
            ],
        )
        self.assertEqual(
            [warning["key"] for warning in warnings],
            ["unknown_top", "truenas.bogus_field", "systems[0].truenas.verfiy_ssl"],
        )
        self.assertEqual(warnings[0]["code"], "unknown_config_key")
        self.assertEqual(warnings[1]["message"], "config.yaml: unknown key `truenas.bogus_field` is ignored.")

    def test_app_verify_ssl_is_no_longer_a_setting(self) -> None:
        self.assertNotIn("verify_ssl", AppConfig.model_fields)
        self.assertNotIn("APP_VERIFY_SSL", APP_ENV_OVERRIDES)
        example = yaml.safe_load((ROOT / "config" / "config.example.yaml").read_text(encoding="utf-8"))
        self.assertNotIn("verify_ssl", example["app"])

        with self.main_ui_environment({}, "app:\n  verify_ssl: true\n"), self.assertLogs("app.config") as logs:
            get_settings()
        self.assertEqual(logs.output, ["WARNING:app.config:config.yaml: unknown key `app.verify_ssl` is ignored."])

    def test_retired_app_host_and_port_start_fine_with_a_pointer_to_env(self) -> None:
        self.assertNotIn("host", AppConfig.model_fields)
        self.assertNotIn("port", AppConfig.model_fields)
        self.assertNotIn("APP_HOST", APP_ENV_OVERRIDES)
        self.assertNotIn("APP_PORT", APP_ENV_OVERRIDES)
        example = yaml.safe_load((ROOT / "config" / "config.example.yaml").read_text(encoding="utf-8"))
        self.assertNotIn("host", example["app"])
        self.assertNotIn("port", example["app"])

        yaml_text = "app:\n  host: 0.0.0.0\n  port: 8080\n  refresh_interval_seconds: 45\n"
        # APP_PORT stays in .env for Compose, and Compose passes .env into the
        # container; the settings loader must neither read it nor complain.
        env = {"APP_HOST": "0.0.0.0", "APP_PORT": "18080"}
        with self.main_ui_environment(env, yaml_text), self.assertLogs("app.config", level="WARNING") as logs:
            settings = get_settings()
            warnings = build_unknown_config_key_warnings(settings)

        pointer = "is no longer used and is ignored; set the main UI port with APP_PORT and its address with APP_BIND_ADDRESS in .env."
        self.assertEqual(
            logs.output,
            [
                f"WARNING:app.config:config.yaml: `app.host` {pointer}",
                f"WARNING:app.config:config.yaml: `app.port` {pointer}",
            ],
        )
        for line in logs.output:
            with self.subTest(line=line):
                self.assertNotIn("did you mean", line)
                self.assertNotIn("\n", line)
        self.assertEqual([warning["key"] for warning in warnings], ["app.host", "app.port"])
        self.assertEqual(warnings[1]["message"], f"config.yaml: `app.port` {pointer}")
        # The rest of the app section still applies.
        self.assertEqual(settings.app.refresh_interval_seconds, 45)
        self.assertNotIn("port", settings.app.model_dump())

    def test_compose_still_publishes_the_ui_from_env(self) -> None:
        compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn('"${APP_BIND_ADDRESS:-0.0.0.0}:${APP_PORT:-8080}:8000"', compose)

    def test_unknown_key_names_the_closest_valid_key(self) -> None:
        yaml_text = "backup:\n  full:\n    enabled: true\nhistroy:\n  timeout_seconds: 5\n"
        with self.main_ui_environment({}, yaml_text), self.assertLogs("app.config", level="WARNING") as logs:
            settings = get_settings()
            warnings = build_unknown_config_key_warnings(settings)

        self.assertEqual(
            logs.output,
            [
                "WARNING:app.config:config.yaml: unknown key `backup` is ignored; did you mean `backups`?",
                "WARNING:app.config:config.yaml: unknown key `histroy` is ignored; did you mean `history`?",
            ],
        )
        self.assertEqual([warning["key"] for warning in warnings], ["backup", "histroy"])

    def test_backups_section_keys_are_checked_against_the_scheduler_policy(self) -> None:
        yaml_text = (
            "backups:\n"
            "  config:\n"
            "    enabled: true\n"
            "    debounce_seconds: 30\n"
            "  full:\n"
            "    enabled: true\n"
            "    shedule: '0 3 * * *'\n"
            "  targets:\n"
            "    - target_id: office-nas\n"
            "      label: Office NAS\n"
            "      provider: sftp\n"
            "      hostnme: nas.example.test\n"
            "      root: /srv/backups/jbod\n"
            "  retention: 5\n"
        )
        with self.main_ui_environment({}, yaml_text), self.assertLogs("app.config", level="WARNING") as logs:
            settings = get_settings()

        self.assertEqual(
            logs.output,
            [
                "WARNING:app.config:config.yaml: unknown key `backups.retention`; "
                "the backup scheduler will not start until it is fixed.",
                "WARNING:app.config:config.yaml: unknown key `backups.full.shedule`; "
                "the backup scheduler will not start until it is fixed. Did you mean `backups.full.schedule`?",
                "WARNING:app.config:config.yaml: unknown key `backups.targets[0].hostnme`; "
                "the backup scheduler will not start until it is fixed. Did you mean `backups.targets[0].hostname`?",
            ],
        )
        # Warn only: the main UI still starts and a valid key elsewhere still applies.
        self.assertEqual(settings.app.refresh_interval_seconds, 30)

    def test_backups_typo_really_stops_the_scheduler_policy(self) -> None:
        from history_service.backup_archive.policy import load_backup_policy

        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "config.yaml"
            config_path.write_text("backups:\n  full:\n    shedule: '0 3 * * *'\n", encoding="utf-8")
            with self.assertRaises(ConfigurationError):
                load_backup_policy(config_path, environ={})

    def test_backups_key_lists_match_the_scheduler_models(self) -> None:
        from dataclasses import fields

        from app.config import BACKUPS_SECTION_KEYS
        from history_service.backup_archive.policy import ConfigClassPolicy, FullClassPolicy, _PolicyDocument
        from history_service.backup_archive.settings import ArchiveTargetSettings

        self.assertEqual(BACKUPS_SECTION_KEYS[""], set(_PolicyDocument.model_fields))
        self.assertEqual(BACKUPS_SECTION_KEYS["config"], set(ConfigClassPolicy.model_fields))
        self.assertEqual(BACKUPS_SECTION_KEYS["full"], set(FullClassPolicy.model_fields))
        self.assertEqual(
            BACKUPS_SECTION_KEYS["targets"],
            {field.name for field in fields(ArchiveTargetSettings)} | {"label", "enabled"},
        )

    def test_every_documented_backups_key_is_known(self) -> None:
        from app.config import collect_unknown_config_keys
        from history_service.backup_archive import policy

        example = policy.__doc__.split("::", 1)[1].split("\n\n")[1]
        documented = yaml.safe_load(example)
        self.assertIn("targets", documented["backups"])
        self.assertEqual(collect_unknown_config_keys(documented), [])


if __name__ == "__main__":
    unittest.main()
