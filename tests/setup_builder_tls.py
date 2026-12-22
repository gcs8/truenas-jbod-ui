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


def certificate(root, n):
    pem, key = root / f'public-{n}.pem', root / f'private-{n}.pem'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'ec', '-pkeyopt', 'ec_paramgen_curve:P-256',
                    '-nodes', '-days', '2', '-subj', f'/CN=Example fixture {n}', '-addext', 'subjectAltName=IP:127.0.0.1',
                    '-addext', 'basicConstraints=critical,CA:FALSE', '-keyout', str(key), '-out', str(pem)],
                   check=True, capture_output=True)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem, key)
    return context, pem.read_bytes()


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
                except ssl.SSLError:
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
        a, pem = certificate(Path(temp), 1)
        b, _ = certificate(Path(temp), 2)
        shown = io.StringIO()
        with server([a, a]) as host:
            saved = tool.confirm_leaf(host, None, lambda: 'yes', shown)
        test.assertEqual(ssl.PEM_cert_to_DER_cert(saved.decode()), ssl.PEM_cert_to_DER_cert(pem.decode()))
        digest = hashlib.sha256(ssl.PEM_cert_to_DER_cert(pem.decode())).hexdigest().upper()
        test.assertIn(':'.join(digest[i:i+2] for i in range(0, len(digest), 2)), shown.getvalue())
        test.assertIn('Example fixture 1', shown.getvalue())
        with server([a, b]) as host, test.assertRaisesRegex(ValueError, 'changed|verify'):
            tool.confirm_leaf(host, None, lambda: 'yes', shown)
        with server([a]) as host, test.assertRaisesRegex(ValueError, 'not accepted'):
            tool.confirm_leaf(host, None, lambda: 'no', shown)
        with server([b]) as host, test.assertRaisesRegex(ValueError, 'changed|verify'):
            tool.confirm_leaf(host, saved, lambda: test.fail('must not reprompt'), shown)


def check_downloaded_installer(manifest):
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
            with server(([a, a, b, b, b] if success else [a, ctx])) as origin:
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
                assert 'tls_pin_leaf: true' in settings
            else:
                assert b'certificate changed' in result.stdout and b'Compare the new fingerprint' in result.stdout
                assert not (folder / 'installation/.accepted-storage.pem').exists()


if __name__ == '__main__':
    import sys
    check_downloaded_installer(sys.argv[1])
