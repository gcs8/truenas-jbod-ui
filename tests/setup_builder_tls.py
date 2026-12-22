"""Exercise the installer's real TLS handshakes against two ephemeral, localhost-only leaf certificates."""
from contextlib import contextmanager
import hashlib
import importlib.util
import io
from pathlib import Path
import socket
import ssl
import subprocess
import tempfile
import threading


def certificate(root, n, *, ca=None):
    pem, key = root / f'public-{n}.pem', root / f'private-{n}.pem'
    if ca is None:
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256',
                        '-nodes', '-days', '2', '-subj', f'/CN=Example fixture {n}', '-addext', 'subjectAltName=IP:127.0.0.1',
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


def ca_pair(root):
    cert, key = root / 'ca.pem', root / 'ca.key'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256',
                    '-nodes', '-days', '2', '-subj', '/CN=Fixture CA',
                    '-addext', 'basicConstraints=critical,CA:TRUE',
                    '-addext', 'keyUsage=critical,keyCertSign,cRLSign',
                    '-keyout', str(key), '-out', str(cert)],
                   check=True, capture_output=True)
    return cert, key


@contextmanager
def server(contexts):
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        sock.listen(2)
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
    import os
    with tempfile.TemporaryDirectory() as temp:
        a, pem = certificate(Path(temp), 1)
        b, _ = certificate(Path(temp), 2)
        shown = io.StringIO()
        with server([a, a, a]) as host:
            saved = tool.confirm_leaf(host, None, lambda: 'yes', shown)
        test.assertEqual(ssl.PEM_cert_to_DER_cert(saved.decode()), ssl.PEM_cert_to_DER_cert(pem.decode()))
        digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem.decode())).hexdigest().upper()
        test.assertIn(':'.join(digest[i:i+2] for i in range(0, len(digest), 2)), shown.getvalue())
        test.assertIn('Example fixture 1', shown.getvalue())
        with server([a, a, b]) as host, test.assertRaisesRegex(ValueError, 'changed|verify'):
            tool.confirm_leaf(host, None, lambda: 'yes', shown)
        with server([a, a]) as host, test.assertRaisesRegex(ValueError, 'not accepted'):
            tool.confirm_leaf(host, None, lambda: 'no', shown)
        with server([b]) as host, test.assertRaisesRegex(ValueError, 'changed|verify'):
            tool.confirm_leaf(host, saved, lambda: test.fail('must not reprompt'), shown)
        ca = ca_pair(Path(temp))
        ca_leaf, _ = certificate(Path(temp), 3, ca=ca)
        old_env = os.environ.get('SSL_CERT_FILE')
        os.environ['SSL_CERT_FILE'] = str(ca[0])
        try:
            with server([ca_leaf]) as host:
                test.assertIsNone(tool.confirm_leaf(host, None, lambda: test.fail('must not prompt for CA-trusted cert'), shown))
        finally:
            if old_env is None:
                os.environ.pop('SSL_CERT_FILE', None)
            else:
                os.environ['SSL_CERT_FILE'] = old_env


def check_downloaded_installer(manifest):
    import json
    import os
    repo = Path(__file__).resolve().parents[1]
    make_zip = """
const fs=require('node:fs'), model=require('./scripts/setup_builder/model'), archive=require('./scripts/setup_builder/zip');
(async()=>{const m=JSON.parse(fs.readFileSync(process.argv[1],'utf8'));
const pack=model.build(m,{...model.defaults(m),host:process.argv[2],key:'fixture only'},'unused');
fs.writeFileSync(process.argv[3],archive.zip(await archive.seal(pack.files,m)));})().catch(()=>process.exit(1));
"""
    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        a, expected = certificate(root, 1)
        b, rotated = certificate(root, 2)
        for name, ctx, success in [('accepted', a, True), ('changed', b, False)]:
            folder = root / name
            folder.mkdir(mode=0o700)
            home = root / ('home-' + name)
            home.mkdir(mode=0o700)
            binary = folder / 'fake-bin'
            binary.mkdir()
            (binary / 'docker').write_text('#!/bin/sh\nprintf "called\\n" >> "$HOME/calls"\n')
            (binary / 'docker').chmod(0o700)
            with server(([a, a, a, b, b, b, b] if success else [a, a, ctx])) as origin:
                subprocess.run(['node', '-e', make_zip, manifest, origin, str(root / 'setup.zip')], cwd=repo, check=True)
                subprocess.run(['unzip', '-q', str(root / 'setup.zip')], cwd=folder, check=True)
                def install():
                    return subprocess.run(['script', '-qefc', './install.sh', '/dev/null'], cwd=folder,
                                          input=b'yes\n', capture_output=True, timeout=12,
                                          env={'HOME': str(home), 'PATH': str(binary) + os.pathsep + '/usr/bin:/bin'})
                result = install()
                if success:
                    installed = folder / 'installation/config/storage-ca.pem'
                    witness = folder / 'installation/.accepted-storage.pem'
                    assert installed.read_bytes() == expected == witness.read_bytes()
                    blocked = install()
                    assert blocked.returncode != 0 and installed.read_bytes() == expected == witness.read_bytes()
                    witness.unlink()  # operator explicitly requests re-acceptance
                    replacement = install()
                    assert replacement.returncode == 0, 're-acceptance must work without --force'
                    assert b'installation/.accepted-storage.pem' in blocked.stdout and b'./install.sh' in blocked.stdout
                    assert installed.read_bytes() == rotated == witness.read_bytes()
            installed = folder / 'installation/config/storage-ca.pem'
            assert (result.returncode == 0) == success, result.stdout[-600:]
            assert b'Example fixture 1' in result.stdout and b'SHA-256 fingerprint' in result.stdout
            assert (home / 'calls').exists() == success
            assert installed.exists() == success
            if success:
                assert ssl.PEM_cert_to_DER_cert(installed.read_text()) == ssl.PEM_cert_to_DER_cert(rotated.decode())
                settings = (folder / 'installation/config/config.yaml').read_text()
                assert 'verify_ssl: true' in settings and 'verify_ssl: false' not in settings
                assert 'tls_pin_leaf' not in settings
            else:
                assert b'certificate changed' in result.stdout and b'Compare the new fingerprint' in result.stdout
                assert b'Replace saved certificate' in result.stdout and b'Add for other controller' in result.stdout
                assert not (folder / 'installation/.accepted-storage.pem').exists()

        pin_manifest = root / 'pin-contract.json'
        pin_data = json.loads(Path(manifest).read_text())
        pin_data['pinsLeaf'] = True
        pin_manifest.write_text(json.dumps(pin_data))

        # Supporting release + self-signed cert pins it.
        ss_folder = root / 'pin-self-signed'
        ss_folder.mkdir(mode=0o700)
        ss_home = root / 'home-pin-ss'
        ss_home.mkdir(mode=0o700)
        ss_bin = ss_folder / 'fake-bin'
        ss_bin.mkdir()
        (ss_bin / 'docker').write_text('#!/bin/sh\nprintf "called\\n" >> "$HOME/calls"\n')
        (ss_bin / 'docker').chmod(0o700)
        with server([a, a, a]) as origin:
            subprocess.run(['node', '-e', make_zip, str(pin_manifest), origin, str(root / 'pin-ss.zip')], cwd=repo, check=True)
            subprocess.run(['unzip', '-q', str(root / 'pin-ss.zip')], cwd=ss_folder, check=True)
            res = subprocess.run(['script', '-qefc', './install.sh', '/dev/null'], cwd=ss_folder,
                                 input=b'yes\n', capture_output=True, timeout=12,
                                 env={'HOME': str(ss_home), 'PATH': str(ss_bin) + os.pathsep + '/usr/bin:/bin'})
        assert res.returncode == 0, res.stdout[-600:]
        ss_settings = (ss_folder / 'installation/config/config.yaml').read_text()
        assert 'tls_pin_leaf: true' in ss_settings and (ss_folder / 'installation/config/storage-ca.pem').is_file()

        # Supporting release + CA-trusted cert skips pinning so renewals keep working.
        ca = ca_pair(root)
        ca_1, _ = certificate(root, 4, ca=ca)
        ca_2, _ = certificate(root, 5, ca=ca)
        ca_folder = root / 'pin-ca-trusted'
        ca_folder.mkdir(mode=0o700)
        ca_home = root / 'home-pin-ca'
        ca_home.mkdir(mode=0o700)
        ca_bin = ca_folder / 'fake-bin'
        ca_bin.mkdir()
        (ca_bin / 'docker').write_text('#!/bin/sh\nprintf "called\\n" >> "$HOME/calls"\n')
        (ca_bin / 'docker').chmod(0o700)
        with server([ca_1, ca_2]) as origin:
            subprocess.run(['node', '-e', make_zip, str(pin_manifest), origin, str(root / 'pin-ca.zip')], cwd=repo, check=True)
            subprocess.run(['unzip', '-q', str(root / 'pin-ca.zip')], cwd=ca_folder, check=True)
            ca_env = {'HOME': str(ca_home), 'SSL_CERT_FILE': str(ca[0]),
                      'PATH': str(ca_bin) + os.pathsep + '/usr/bin:/bin'}
            first_run = subprocess.run(['./install.sh'], cwd=ca_folder, stdin=subprocess.DEVNULL,
                                       capture_output=True, timeout=12, env=ca_env)
            rerun = subprocess.run(['./install.sh'], cwd=ca_folder, stdin=subprocess.DEVNULL,
                                   capture_output=True, timeout=12, env=ca_env)
        assert first_run.returncode == 0 and rerun.returncode == 0, (first_run.stderr, rerun.stderr)
        ca_settings = (ca_folder / 'installation/config/config.yaml').read_text()
        ca_dotenv = (ca_folder / 'installation/.env').read_text()
        assert 'verify_ssl: true' in ca_settings
        assert 'tls_pin_leaf' not in ca_settings
        assert 'tls_ca_bundle_path' not in ca_settings
        assert 'TRUENAS_TLS_CA_BUNDLE_PATH' not in ca_dotenv
        assert not (ca_folder / 'installation/config/storage-ca.pem').exists()
        assert not (ca_folder / 'installation/.accepted-storage.pem').exists()


if __name__ == '__main__':
    import sys
    check_downloaded_installer(sys.argv[1])
