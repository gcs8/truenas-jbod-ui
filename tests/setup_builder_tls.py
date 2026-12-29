"""Exercise the installer's real TLS handshakes and container-style app verification."""
import asyncio
from contextlib import contextmanager
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
from unittest.mock import patch


def certificate(root, n, *, ca=None, san='IP:127.0.0.1'):
    pem, key = root / f'public-{n}.pem', root / f'private-{n}.pem'
    if ca is None:
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256',
                        '-nodes', '-days', '2', '-subj', f'/CN=Example fixture {n}', '-addext', f'subjectAltName={san}',
                        '-addext', 'basicConstraints=critical,CA:FALSE', '-keyout', str(key), '-out', str(pem)],
                       check=True, capture_output=True)
    else:
        ca_cert, ca_key = ca
        csr, ext = root / f'csr-{n}.pem', root / f'ext-{n}.cnf'
        ext.write_text('subjectAltName=IP:127.0.0.1\nbasicConstraints=critical,CA:FALSE\n')
        subprocess.run(['openssl', 'req', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256',
                        '-nodes', '-subj', f'/CN=Example fixture {n}', '-keyout', str(key), '-out', str(csr)],
                       check=True, capture_output=True)
        subprocess.run(['openssl', 'x509', '-req', '-in', str(csr), '-CA', str(ca_cert), '-CAkey', str(ca_key),
                        '-CAcreateserial', '-days', '2', '-extfile', str(ext), '-out', str(pem)],
                       check=True, capture_output=True)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem, key)
    return context, pem.read_bytes()


def ca_pair(root, name='ca'):
    cert, key = root / f'{name}.pem', root / f'{name}.key'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256',
                    '-nodes', '-days', '2', '-subj', f'/CN=Fixture {name}',
                    '-addext', 'basicConstraints=critical,CA:TRUE',
                    '-addext', 'keyUsage=critical,keyCertSign,cRLSign',
                    '-keyout', str(key), '-out', str(cert)],
                   check=True, capture_output=True)
    return cert, key


@contextmanager
def server(contexts):
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        sock.listen(4)
        sock.settimeout(15)
        calls = []

        def serve():
            for ctx in contexts:
                peer, _ = sock.accept()
                calls.append(True)
                try:
                    with ctx.wrap_socket(peer, server_side=True):
                        pass
                except (ssl.SSLError, OSError):
                    peer.close()  # the client refused a changed leaf
        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        try:
            yield f'https://127.0.0.1:{sock.getsockname()[1]}'
        finally:
            worker.join(17)
            assert not worker.is_alive() and len(calls) == len(contexts)


def check_certificate_confirmation(test, helper):
    spec = importlib.util.spec_from_file_location('fixture_storage_trust', helper)
    assert spec and spec.loader
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        a, pem = certificate(root, 1)
        b, _ = certificate(root, 2)
        shown = io.StringIO()
        with server([a, a, a]) as host:
            saved, pinned, _ = tool.confirm_leaf(host, None, lambda: 'yes', shown)
        test.assertTrue(pinned)
        test.assertEqual(ssl.PEM_cert_to_DER_cert(saved.decode()), ssl.PEM_cert_to_DER_cert(pem.decode()))
        digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem.decode())).hexdigest().upper()
        test.assertIn(':'.join(digest[i:i+2] for i in range(0, len(digest), 2)), shown.getvalue())
        test.assertIn('Example fixture 1', shown.getvalue())
        with server([a, a, b]) as host, test.assertRaisesRegex(ValueError, "Trust this server's certificate"):
            try:
                tool.confirm_leaf(host, None, lambda: 'yes', shown, pins_leaf=False)
            except ValueError as exc:
                test.assertNotIn('Replace saved certificate', str(exc))
                raise
        with server([a, a, b]) as host, test.assertRaisesRegex(ValueError, 'Replace saved certificate.*Add for other controller'):
            tool.confirm_leaf(host, None, lambda: 'yes', shown, pins_leaf=True)
        with server([a, a]) as host, test.assertRaisesRegex(ValueError, 'not accepted'):
            tool.confirm_leaf(host, None, lambda: 'no', shown)
        with server([b]) as host, test.assertRaisesRegex(ValueError, 'changed|verify'):
            tool.confirm_leaf(host, saved, lambda: test.fail('must not reprompt'), shown)
        factory, _ = certificate(root, 'local', san='DNS:localhost')
        other, _ = certificate(root, 'other', san='DNS:other.example.test')
        for contexts, truenas, pins in [([factory] * 3, False, True), ([factory] * 3, True, False),
                                        ([other] * 4, True, True), ([factory] * 3 + [other], True, True)]:
            with server(contexts) as host, test.assertRaisesRegex(ValueError, 'verify|changed'):
                tool.confirm_leaf(host, None, lambda: 'yes', shown, pins_leaf=pins, truenas=truenas)
        ca = ca_pair(root)
        ca_leaf, ca_pem = certificate(root, 3, ca=ca)
        ca_other, _ = certificate(root, 4, ca=ca)
        empty_dir = root / 'empty-certs'
        empty_dir.mkdir()
        ca_out = io.StringIO()
        with patch.dict(os.environ, {'SSL_CERT_FILE': str(ca[0]), 'SSL_CERT_DIR': str(empty_dir)}):
            with server([ca_leaf, ca_leaf]) as host:
                ca_saved, ca_pinned, _ = tool.confirm_leaf(
                    host, None, lambda: test.fail('must not prompt for CA-trusted cert'), ca_out, pins_leaf=True,
                )
            test.assertFalse(ca_pinned)
            test.assertEqual(ssl.PEM_cert_to_DER_cert(ca_saved.decode()), ssl.PEM_cert_to_DER_cert(ca_pem.decode()))
            ca_text = ca_out.getvalue()
            ca_digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(ca_pem.decode())).hexdigest().upper()
            test.assertIn('Fixture ca', ca_text)
            test.assertIn(':'.join(ca_digest[i:i+2] for i in range(0, len(ca_digest), 2)), ca_text)
            test.assertIn('config/storage-ca.pem', ca_text)
            test.assertIn('public CA', ca_text)
            test.assertIn('./install.sh', ca_text)
            test.assertNotIn('skipping', ca_text)
            test.assertNotIn('renewals from trusted CAs', ca_text)
            with server([ca_leaf, ca_other]) as host, test.assertRaisesRegex(ValueError, 'changed|verify'):
                tool.confirm_leaf(
                    host, None, lambda: test.fail('must not prompt for CA-trusted cert'), ca_out, pins_leaf=True,
                )


def _setup_pkg(root, name):
    folder = root / name
    folder.mkdir(mode=0o700)
    home = root / f'home-{name}'
    home.mkdir(mode=0o700)
    binary = folder / 'fake-bin'
    binary.mkdir()
    (binary / 'docker').write_text('#!/bin/sh\nprintf "called\\n" >> "$HOME/calls"\n')
    (binary / 'docker').chmod(0o700)
    return folder, home, binary


def _run_install(folder, env, *, tty=False, force=False):
    if tty:
        return subprocess.run(['script', '-qefc', './install.sh', '/dev/null'], cwd=folder,
                              input=b'yes\n', capture_output=True, timeout=15, env=env)
    return subprocess.run(['./install.sh'] + (['--force'] if force else []), cwd=folder, stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=15, env=env)


def _out(result):
    return (result.stdout + result.stderr).decode('utf-8', 'replace')


def _der(pem):
    return ssl.PEM_cert_to_DER_cert(pem.decode('ascii') if isinstance(pem, bytes) else pem)


def _app_connects(install_dir, server_ctx, container_ca, empty_dir):
    from app.config import load_settings
    from app.services import tls_context

    dotenv = dict(
        line.split('=', 1) for line in (install_dir / '.env').read_text().splitlines()
        if line and not line.startswith('#')
    )
    if dotenv.get('TRUENAS_TLS_CA_BUNDLE_PATH') == '/app/config/storage-ca.pem':
        dotenv['TRUENAS_TLS_CA_BUNDLE_PATH'] = str(install_dir / 'config/storage-ca.pem')
    dotenv.update({
        'APP_CONFIG_PATH': str(install_dir / 'config/config.yaml'),
        'TRUENAS_API_KEY_FILE': str(install_dir / 'secrets/truenas_api_key'),
        'SSL_CERT_FILE': str(container_ca),
        'SSL_CERT_DIR': str(empty_dir),
    })
    tls_context._TLS_CONTEXT_CACHE.clear()
    tls_context._pinned_context.cache_clear()
    with patch.dict(os.environ, dotenv, clear=True):
        cfg = load_settings(create_directories=False).systems[0].truenas
        if cfg.tls_ca_bundle_path == '/app/config/storage-ca.pem':
            cfg = cfg.model_copy(update={'tls_ca_bundle_path': str(install_dir / 'config/storage-ca.pem')})
        ctx = tls_context.build_tls_client_context(cfg)

    with server([server_ctx, server_ctx]) as origin:
        port = int(origin.rsplit(':', 1)[1])
        try:
            with socket.create_connection(('127.0.0.1', port), timeout=5) as raw:
                with ctx.wrap_socket(raw, server_hostname=tls_context.resolve_tls_server_name(cfg)):
                    sock_ok = True
        except ssl.SSLError:
            sock_ok = False

        async def connect_ssl_object():
            try:
                _reader, writer = await asyncio.open_connection('127.0.0.1', port, ssl=ctx, server_hostname=tls_context.resolve_tls_server_name(cfg))
            except ssl.SSLError:
                return False
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
            return True

        obj_ok = asyncio.run(connect_ssl_object())
    assert sock_ok == obj_ok, f'SSLSocket={sock_ok} disagreed with SSLObject={obj_ok}'
    return sock_ok


def check_downloaded_installer(manifest):
    repo = Path(__file__).resolve().parents[1]
    if str(repo) not in sys.path:
        sys.path.insert(0, str(repo))
    make_zip = """
const fs=require('node:fs'), model=require('./scripts/setup_builder/model'), archive=require('./scripts/setup_builder/zip');
(async()=>{const m=JSON.parse(fs.readFileSync(process.argv[1],'utf8'));
const pack=model.build(m,{...model.defaults(m),host:process.argv[2],key:'fixture only'},'unused');
fs.writeFileSync(process.argv[3],archive.zip(await archive.seal(pack.files,m)));})().catch(()=>process.exit(1));
"""
    base_data = json.loads(Path(manifest).read_text())
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        empty_dir = root / 'empty-certs'
        empty_dir.mkdir()
        public_ca = ca_pair(root, 'public-ca')
        host_ca = ca_pair(root, 'host-ca')
        host_bundle = root / 'host-ca-bundle.pem'
        host_bundle.write_bytes(public_ca[0].read_bytes() + host_ca[0].read_bytes())
        container_bundle = public_ca[0]  # omits host_ca on purpose

        ss_1, ss_1_pem = certificate(root, 1)
        ss_2, ss_2_pem = certificate(root, 2)
        pub_1, pub_1_pem = certificate(root, 3, ca=public_ca)
        pub_2, pub_2_pem = certificate(root, 4, ca=public_ca)
        host_1, host_1_pem = certificate(root, 5, ca=host_ca)
        host_2, host_2_pem = certificate(root, 6, ca=host_ca)

        def build_and_unpack(folder, mpath, origin, zip_name):
            z = root / zip_name
            subprocess.run(['node', '-e', make_zip, str(mpath), origin, str(z)], cwd=repo, check=True)
            subprocess.run(['unzip', '-q', str(z)], cwd=folder, check=True)

        def make_env(home, binary):
            return {
                'HOME': str(home),
                'SSL_CERT_FILE': str(host_bundle),
                'SSL_CERT_DIR': str(empty_dir),
                'PATH': str(binary) + os.pathsep + '/usr/bin:/bin',
            }

        for tag, pins_leaf in [('v024', False), ('pin', True)]:
            mpath = root / f'contract-{tag}.json'
            mpath.write_text(json.dumps({**base_data, 'pinsLeaf': pins_leaf}))

            # 1. Self-signed: install, renewal blocked, delete witness and re-accept without --force.
            folder, home, binary = _setup_pkg(root, f'{tag}-ss')
            env = make_env(home, binary)
            with server([ss_1, ss_1, ss_1, ss_2, ss_2, ss_2, ss_2]) as origin:
                build_and_unpack(folder, mpath, origin, f'{tag}-ss.zip')
                first = _run_install(folder, env, tty=True)
                assert first.returncode == 0, _out(first)
                install = folder / 'installation'
                ca_file, witness = install / 'config/storage-ca.pem', install / '.accepted-storage.pem'
                assert _der(ca_file.read_bytes()) == _der(ss_1_pem) == _der(witness.read_bytes())
                cfg = (install / 'config/config.yaml').read_text()
                assert ('tls_pin_leaf: true' in cfg) == pins_leaf
                assert 'verify_ssl: true' in cfg and 'verify_ssl: false' not in cfg
                assert _app_connects(install, ss_1, container_bundle, empty_dir)
                assert not _app_connects(install, ss_2, container_bundle, empty_dir)
                blocked = _run_install(folder, env, tty=True)
                assert blocked.returncode != 0
                bout = _out(blocked)
                assert 'installation/.accepted-storage.pem' in bout and './install.sh' in bout
                if pins_leaf:
                    assert 'Replace saved certificate' in bout and 'Add for other controller' in bout
                else:
                    assert "Trust this server's certificate" in bout and 'Replace saved certificate' not in bout
                witness.unlink()
                rerun = _run_install(folder, env, tty=True)
                assert rerun.returncode == 0, _out(rerun)
                assert _der(ca_file.read_bytes()) == _der(ss_2_pem) == _der(witness.read_bytes())
                assert _app_connects(install, ss_2, container_bundle, empty_dir)
                assert not _app_connects(install, ss_1, container_bundle, empty_dir)

            # 2. Public CA (simulated): saved to storage-ca.pem without pinning; renewal works before and after rerun.
            folder, home, binary = _setup_pkg(root, f'{tag}-pub')
            env = make_env(home, binary)
            with server([pub_1, pub_1, pub_2, pub_2]) as origin:
                build_and_unpack(folder, mpath, origin, f'{tag}-pub.zip')
                first = _run_install(folder, env)
                assert first.returncode == 0, _out(first)
                assert 'config/storage-ca.pem' in _out(first) and 'skipping' not in _out(first)
                install = folder / 'installation'
                ca_file, witness = install / 'config/storage-ca.pem', install / '.accepted-storage.pem'
                assert _der(ca_file.read_bytes()) == _der(pub_1_pem) and not witness.exists()
                cfg, dotenv = (install / 'config/config.yaml').read_text(), (install / '.env').read_text()
                assert 'tls_pin_leaf' not in cfg and 'tls_ca_bundle_path: "/app/config/storage-ca.pem"' in cfg
                assert 'TRUENAS_TLS_CA_BUNDLE_PATH=/app/config/storage-ca.pem' in dotenv
                assert _app_connects(install, pub_1, container_bundle, empty_dir)
                assert _app_connects(install, pub_2, container_bundle, empty_dir)  # renewal before rerun
                (install / 'config/config.yaml').write_text(cfg + '# Admin save\n')
                rerun = _run_install(folder, env)
                assert rerun.returncode == 0, _out(rerun)
                assert _der(ca_file.read_bytes()) == _der(pub_2_pem) and not witness.exists()
                assert _app_connects(install, pub_2, container_bundle, empty_dir)

            # 3. Host-only CA (absent from container): saved to storage-ca.pem; app connects initially and after rerun.
            folder, home, binary = _setup_pkg(root, f'{tag}-host')
            env = make_env(home, binary)
            with server([host_1, host_1, host_2, host_2, host_2, host_2]) as origin:
                build_and_unpack(folder, mpath, origin, f'{tag}-host.zip')
                first = _run_install(folder, env)
                assert first.returncode == 0, _out(first)
                assert 'config/storage-ca.pem' in _out(first) and 'skipping' not in _out(first)
                install = folder / 'installation'
                ca_file, witness = install / 'config/storage-ca.pem', install / '.accepted-storage.pem'
                assert _der(ca_file.read_bytes()) == _der(host_1_pem) and not witness.exists()
                cfg, dotenv = (install / 'config/config.yaml').read_text(), (install / '.env').read_text()
                assert 'tls_pin_leaf' not in cfg and 'tls_ca_bundle_path: "/app/config/storage-ca.pem"' in cfg
                assert 'TRUENAS_TLS_CA_BUNDLE_PATH=/app/config/storage-ca.pem' in dotenv
                assert _app_connects(install, host_1, container_bundle, empty_dir)
                assert not _app_connects(install, host_2, container_bundle, empty_dir)
                config = install / 'config/config.yaml'
                config.write_text(cfg + '# Admin save\n')
                config.chmod(0)
                rerun = _run_install(folder, env, force=True)
                config.chmod(0o600)
                assert config.read_text() == cfg + '# Admin save\n'
                assert rerun.returncode == 0 and 'Admin' in _out(rerun), _out(rerun)
                assert _der(ca_file.read_bytes()) == _der(host_1_pem)
                rerun = _run_install(folder, env)
                assert rerun.returncode == 0, _out(rerun)
                assert _der(ca_file.read_bytes()) == _der(host_2_pem) and not witness.exists()
                assert _app_connects(install, host_2, container_bundle, empty_dir)

            # 4. N2: self-signed -> delete witness -> host-only CA succeeds without --force.
            folder, home, binary = _setup_pkg(root, f'{tag}-n2')
            env = make_env(home, binary)
            extra = [ss_1, ss_1, ss_1] if pins_leaf else []
            with server([ss_1, ss_1, ss_1, host_1, host_1, *extra]) as origin:
                build_and_unpack(folder, mpath, origin, f'{tag}-n2.zip')
                assert _run_install(folder, env, tty=True).returncode == 0
                install = folder / 'installation'
                (install / '.accepted-storage.pem').unlink()
                moved = _run_install(folder, env)
                assert moved.returncode == 0, _out(moved)
                moved_out = _out(moved)
                host_digest = hashlib.sha256(_der(host_1_pem)).hexdigest().upper()
                assert 'Fixture host-ca' in moved_out
                assert ':'.join(host_digest[i:i+2] for i in range(0, len(host_digest), 2)) in moved_out
                assert 'public CA' in moved_out and './install.sh' in moved_out
                assert 'renewals from trusted CAs' not in moved_out
                assert 'tls_pin_leaf' not in (install / 'config/config.yaml').read_text()
                assert not (install / '.accepted-storage.pem').exists()
                assert _der((install / 'config/storage-ca.pem').read_bytes()) == _der(host_1_pem)
                assert _app_connects(install, host_1, container_bundle, empty_dir)
                if pins_leaf:
                    # Transition back: host-trusted -> self-signed restores pin without --force.
                    back = _run_install(folder, env, tty=True)
                    assert back.returncode == 0, _out(back)
                    assert 'tls_pin_leaf: true' in (install / 'config/config.yaml').read_text()
                    assert _der((install / '.accepted-storage.pem').read_bytes()) == _der(ss_1_pem)
                    assert _app_connects(install, ss_1, container_bundle, empty_dir)
                    assert not _app_connects(install, ss_2, container_bundle, empty_dir)

        factory, _ = certificate(root, 'factory', san='DNS:localhost')
        folder, home, binary = _setup_pkg(root, 'factory')
        env = make_env(home, binary)
        with server([factory] * 6 + [ss_1] * 3) as origin:
            build_and_unpack(folder, root / 'contract-pin.json', origin, 'factory.zip')
            first = _run_install(folder, env, tty=True)
            assert first.returncode == 0, _out(first)
            install = folder / 'installation'
            cfg = install / 'config/config.yaml'
            saved = cfg.read_text()
            assert 'tls_server_name: localhost' in saved and 'tls_pin_leaf: true' in saved
            cfg.write_text(saved + '# saved in Admin\n')
            assert _app_connects(install, factory, container_bundle, empty_dir)
            assert _run_install(folder, env).returncode == 0
            assert cfg.read_text() == saved + '# saved in Admin\n'
            cfg.write_text(saved)
            (install / '.accepted-storage.pem').unlink()
            assert _run_install(folder, env, tty=True).returncode == 0
            assert 'tls_server_name' not in cfg.read_text()

        # 5. Person-edited files stay protected without --force.
        pin_manifest = root / 'contract-pin.json'
        folder, home, binary = _setup_pkg(root, 'protect-cfg')
        env = make_env(home, binary)
        with server([ss_1, ss_1, ss_1, ss_2, host_1, host_1, ss_2, ss_2, ss_2]) as origin:
            build_and_unpack(folder, pin_manifest, origin, 'protect-cfg.zip')
            assert _run_install(folder, env, tty=True).returncode == 0
            cfg_path = folder / 'installation/config/config.yaml'
            cfg_path.write_text(cfg_path.read_text() + '# operator edit\n')
            edited = cfg_path.read_bytes()
            witness = folder / 'installation/.accepted-storage.pem'
            switched = _run_install(folder, env)
            assert switched.returncode == 0 and 'Admin' in _out(switched)
            assert _der(witness.read_bytes()) == _der(ss_1_pem)
            witness.unlink()
            for tty in (False, True):
                rerun = _run_install(folder, env, tty=tty)
                assert rerun.returncode == 0, _out(rerun)
                assert _der((cfg_path.parent / 'storage-ca.pem').read_bytes()) == _der(ss_1_pem)
                assert not witness.exists()
                assert cfg_path.read_bytes() == edited

        folder, home, binary = _setup_pkg(root, 'protect-ca')
        env = make_env(home, binary)
        with server([host_1, host_1, host_2, host_2]) as origin:
            build_and_unpack(folder, pin_manifest, origin, 'protect-ca.zip')
            assert _run_install(folder, env).returncode == 0
            ca_path = folder / 'installation/config/storage-ca.pem'
            ca_path.write_text(ca_path.read_text() + '# operator edit\n')
            edited = ca_path.read_bytes()
            refused = _run_install(folder, env)
            assert refused.returncode != 0 and 'An installed file has changed' in _out(refused)
            assert ca_path.read_bytes() == edited

        # N3: a pin line added by hand on a host-trusted install stays protected on rerun.
        for label, first_ctx, first_pem, second_ctx in [
            ('n3-pub', pub_1, pub_1_pem, pub_2),
            ('n3-host', host_1, host_1_pem, host_2),
        ]:
            folder, home, binary = _setup_pkg(root, label)
            env = make_env(home, binary)
            with server([first_ctx, first_ctx, second_ctx, second_ctx]) as origin:
                build_and_unpack(folder, pin_manifest, origin, f'{label}.zip')
                assert _run_install(folder, env).returncode == 0
                install = folder / 'installation'
                cfg_path = install / 'config/config.yaml'
                ca_path = install / 'config/storage-ca.pem'
                assert 'tls_pin_leaf' not in cfg_path.read_text()
                cfg_path.write_text(cfg_path.read_text() + '  tls_pin_leaf: true\n')
                if label == 'n3-host':
                    import yaml
                    settings = yaml.safe_load(cfg_path.read_bytes())
                    settings['systems'] = [{'id': 'default', 'truenas': settings.pop('truenas')}]
                    cfg_path.write_text(yaml.safe_dump(settings))
                edited = cfg_path.read_bytes()
                assert _app_connects(install, first_ctx, container_bundle, empty_dir)
                assert not _app_connects(install, second_ctx, container_bundle, empty_dir)
                kept = _run_install(folder, env)
                assert kept.returncode == 0 and 'Admin' in _out(kept)
                assert cfg_path.read_bytes() == edited
                assert _der(ca_path.read_bytes()) == _der(first_pem)
                assert _app_connects(install, first_ctx, container_bundle, empty_dir)
                assert not _app_connects(install, second_ctx, container_bundle, empty_dir)


if __name__ == '__main__':
    check_downloaded_installer(sys.argv[1])
