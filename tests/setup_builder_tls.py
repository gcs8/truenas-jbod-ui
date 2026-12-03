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
        sock.settimeout(4)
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
            worker.join(6)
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
