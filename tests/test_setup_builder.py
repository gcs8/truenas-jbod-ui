"""A release checkout is supplied by the build; Compose runs on the browser CI leg."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import yaml

from app.config import load_settings

ROOT = Path(__file__).resolve().parents[1]


class SetupBuilderTests(unittest.TestCase):
    def test_installer_confirms_the_exact_leaf(self):
        helper = ROOT / 'scripts/setup_builder/storage_trust.py'
        self.assertTrue(helper.is_file(), 'missing exact-leaf confirmation for the installer')
        import importlib.util
        spec = importlib.util.spec_from_file_location('setup_builder_trust_test', ROOT / 'tests/setup_builder_tls.py')
        assert spec and spec.loader
        fixture = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fixture)
        fixture.check_certificate_confirmation(self, helper)

    def test_release_package_matrix(self):
        script = ROOT / 'scripts/build_setup_builder.py'
        self.assertTrue(script.is_file(), 'missing release-aware setup generator')
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            from scripts.build_setup_builder import manifest as build_manifest
            supplied = os.environ.get('SETUP_BUILDER_MANIFEST')
            manifest = Path(supplied).read_bytes() if supplied else json.dumps(build_manifest(ROOT)).encode()
            model = json.loads(manifest)
            # Independent release record: use the published multi-arch index, not an amd64 child or predecessor digest.
            wrap = (ROOT / 'docs' / f"RELEASE_WRAP_{model['release'][1:]}.md").read_text()
            line, = (line for line in wrap.splitlines() if line.startswith('| GHCR publish verification | yes |'))
            self.assertRegex(model['image'], r'^ghcr\.io/gcs8/truenas-jbod-ui@sha256:[0-9a-f]{64}$')
            self.assertIn(f"`{model['image']}`", line)
            self.assertRegex(line, rf"(?i)\brevision\s+`{model['releaseRevision']}`")
            cases = json.loads(subprocess.check_output(['node', 'tests/setup_builder_samples.js'],
                                                       input=manifest, cwd=ROOT))
            self.assertEqual({(r['platform'], r['mask']) for r in cases},
                             {(p, i) for p in model['platforms'] for i in range(8)})
            for row in cases:
                with self.subTest(platform=row['platform'], mask=row['mask']):
                    self.check_sample(root / (row['platform'] + str(row['mask'])), row, model)

    def check_sample(self, root, row, model):
        files = row['files']
        for name, data in files.items():
            dest = root / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(data, encoding='utf-8')
            dest.chmod(0o600)  # Unix mode recorded by the builder's ZIP writer.
        compose = yaml.safe_load(files['docker-compose.yml'])
        self.assertNotIn('example value', files['config/config.yaml'] + files['.env'] + files['README.txt'])
        env = dict(line.split('=', 1) for line in files['.env'].splitlines() if line and not line.startswith('#'))
        mask = row['mask']
        expected_image = model['image'].partition('@')[0] + ':latest' if mask & 4 else model['image']
        self.assertEqual(env['JBOD_UI_IMAGE'], expected_image)
        self.assertEqual(env['APP_BIND_ADDRESS'], '0.0.0.0' if mask & 1 else '127.0.0.1')
        self.assertEqual(env['ADMIN_BIND_ADDRESS'], '0.0.0.0' if mask == 7 else '127.0.0.1')
        package = json.loads(files['manifest.json'])
        self.assertEqual(package['network_access'], 'lan' if mask & 1 else 'local')
        self.assertEqual(package['updates'], 'latest' if mask & 4 else 'release')
        self.assertEqual(package['image'], expected_image)
        self.assertEqual(package['certificate_trust'], 'ssh' if row['platform'] in {'esxi', 'linux'}
                         else ('first', 'system', 'file')[mask % 3])
        self.assertEqual(package['release_digest'], model['image'].split('@')[1])
        self.assertEqual(env['APP_PUBLIC_ORIGIN'], 'https://ui.example.test' if mask == 7
                         else 'http://' + ('docker-host.invalid' if mask & 1 else '127.0.0.1') + ':8080')
        if mask & 2:
            self.assertEqual(env['ADMIN_AUTO_STOP_SECONDS'], '0')  # released Compose files may default to an hour
            self.assertEqual(env['ADMIN_PUBLIC_ORIGIN'], 'http://' + ('docker-host.invalid' if mask == 7 else '127.0.0.1') + ':8082')
        expected = {'enclosure-ui'} | {f'enclosure-{p}' for i, p in enumerate(('history','admin','backup-scheduler')) if mask & (1 << i)}
        self.assertEqual(set(compose['services']), set(model['compose']['services']))
        profiles = set(env['COMPOSE_PROFILES'].split(','))
        self.assertEqual({n for n, svc in compose['services'].items()
                          if not svc.get('profiles') or profiles.intersection(svc['profiles'])}, expected)
        for svc in compose['services'].values():
            self.assertEqual(svc['image'], '${JBOD_UI_IMAGE:-' + expected_image + '}')
        self.assertEqual(compose['volumes'], model['compose']['volumes'])
        for name in ('enclosure-ui', 'enclosure-history'):
            self.assertIn('history_refresh_token', compose['services'][name]['secrets'])
        ui = compose['services']['enclosure-ui']
        active = None
        if os.environ.get('SETUP_BUILDER_COMPOSE') == '1':
            env_cmd = {k: os.environ[k] for k in ('PATH', 'HOME', 'DOCKER_CONFIG') if k in os.environ}
            cli = ['docker', 'compose'] if shutil.which('docker') else ['docker-compose']
            active = json.loads(subprocess.check_output([*cli, '-p', 'sample', 'config', '--format', 'json'],
                                                         cwd=root, env=env_cmd))['services']
            self.assertEqual(set(active), expected)
            self.assertTrue(all(s['image'] == expected_image for s in active.values()))
            if not mask and row['platform'] == 'core':
                updated = {**env_cmd, 'JBOD_UI_IMAGE': 'example.test/ui:v2', 'COMPOSE_PROFILES': 'history,admin'}
                later = json.loads(subprocess.check_output([*cli, '-p', 'sample', 'config', '--format', 'json'],
                                                           cwd=root, env=updated))['services']
                self.assertEqual(set(later), {'enclosure-ui', 'enclosure-history', 'enclosure-admin'})
                self.assertTrue(all(s['image'] == updated['JBOD_UI_IMAGE'] for s in later.values()))
            effective = active
            self.assertEqual(set(effective), expected)
            env = effective['enclosure-ui']['environment']
            if mask & 1:
                self.assertEqual(env['HISTORY_REFRESH_TOKEN_FILE'], effective['enclosure-history']['environment']['HISTORY_REFRESH_TOKEN_FILE'])
                self.assertEqual(effective['enclosure-history']['environment']['HISTORY_PUBLIC_ORIGIN'], 'http://127.0.0.1:8081')
            if mask & 2:
                admin = effective['enclosure-admin']
                self.assertEqual(admin['environment']['ADMIN_AUTH_MODE'], 'basic')
                self.assertEqual(admin['ports'][0]['host_ip'], '0.0.0.0' if mask == 7 else '127.0.0.1')
                self.assertEqual(env['ADMIN_AUTH_MODE'], admin['environment']['ADMIN_AUTH_MODE'])
            if mask & 4:
                self.assertIn(str(env['APP_GID']), effective['enclosure-backup-scheduler']['group_add'])
        else:
            env.update({k: v for k, v in ui['environment'].items() if k.endswith('_FILE')})
        def local_files(values):
            return {k: str(root / compose['secrets'][Path(v).name]['file'])
                    if k.endswith('_FILE') and str(v).startswith('/run/secrets/') else v for k, v in values.items()}

        env = local_files(env)
        if active is not None:
            from app.read_ui_auth_config import load_read_ui_auth_settings
            from history_service.config import get_history_settings
            with patch.dict(os.environ, env, clear=True):
                auth = load_read_ui_auth_settings()
                self.assertEqual(auth.auth_mode, 'basic' if mask & 3 else 'network')
                if mask == 7:
                    assert auth.auth_password is not None
                    self.assertEqual(auth.auth_password.get_secret_value(), 'example login')
            if mask & 1:
                henv = local_files(active['enclosure-history']['environment'])
                # Translate the container volume into the disposable sample, not host /app.
                for k in ('HISTORY_SQLITE_PATH', 'HISTORY_BACKUP_DIR'):
                    henv[k] = str(root / Path(henv[k]).relative_to('/app'))
                with patch.dict(os.environ, henv, clear=True):
                    get_history_settings.cache_clear()
                    history = get_history_settings()
                    self.assertEqual(history.refresh_auth_mode, 'token')
                    assert history.refresh_token is not None
                    self.assertEqual(history.refresh_token.get_secret_value(), 'synthetic-refresh-token')
                    get_history_settings.cache_clear()
        with patch.dict(os.environ, {**env, 'APP_CONFIG_PATH': str(root / 'config/config.yaml')}, clear=True):
            loaded = load_settings(create_directories=False)
            self.assertEqual(loaded.app.public_origin, env['APP_PUBLIC_ORIGIN'])
            s = loaded.systems[0]
        self.assertEqual(s.truenas.platform, row['platform'])
        self.assertEqual(s.truenas.tls_ca_bundle_path, '/app/config/storage-ca.pem'
                         if mask % 3 != 1 and row['platform'] not in {'linux', 'esxi'} else None)
        self.assertEqual(s.truenas.host, 'https://array.example.test:9443')
        self.assertTrue(s.truenas.verify_ssl)
        first = bool(model.get('pinsLeaf')) and package['certificate_trust'] == 'first'
        config = yaml.safe_load(files['config/config.yaml'])
        self.assertEqual(config.get('truenas', {}).get('tls_pin_leaf', False), first)
        if not model.get('pinsLeaf'):
            self.assertNotIn('tls_pin_leaf', config.get('truenas', {}))
        if not os.environ.get('SETUP_BUILDER_MANIFEST'):
            self.assertEqual(getattr(s.truenas, 'tls_pin_leaf', False), first)
        if row['platform'] in {'core', 'scale'}:
            self.assertEqual(s.truenas.api_key, 'example value $!#')
        if row['platform'] == 'quantastor':
            self.assertEqual((s.truenas.api_user, s.truenas.api_password), ('reader', 'example value $!#'))
        self.assertEqual(s.ssh.enabled, mask == 7 or row['platform'] in {'linux', 'esxi'})
        if row['platform'] in {'linux', 'esxi'}:
            self.assertEqual(s.ssh.port, 9443)
            if mask == 7:
                self.assertIn(s.default_profile_id, model['profiles'])
        if s.ssh.enabled:
            self.assertTrue(s.ssh.strict_host_key_checking)
            self.assertEqual(s.ssh.commands, model['sshCommands'][row['platform']])
