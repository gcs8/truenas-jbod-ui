"""Credential-free inspection; return a PEM leaf only after confirmation and a verified second handshake."""
import hashlib
import socket
import ssl
import subprocess
from urllib.parse import urlsplit


def confirm_leaf(address, cached, answer, output):
    url = urlsplit(address)
    if (url.scheme != 'https' or not url.hostname or url.username is not None or url.password is not None
            or url.query or url.fragment or url.path not in ('', '/') or url.port == 0):
        raise ValueError('Use the HTTPS name and port of your storage box.')

    def peer(context):
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        with socket.create_connection((url.hostname, url.port or 443), timeout=8) as raw:
            with context.wrap_socket(raw, server_hostname=url.hostname) as conn:
                return conn.getpeercert(binary_form=True)

    if cached is None:
        default = ssl.create_default_context()
        try:
            if peer(default):
                print('Storage box:', address,
                      '\nThe certificate is already valid under the normal trusted CAs; '
                      'skipping certificate pinning so renewals keep working.',
                      file=output, flush=True)
                return None
        except ssl.SSLError:
            pass
        except OSError:
            raise ValueError('Could not inspect the storage certificate. Check its HTTPS address and port.') from None
        # Mirrors Admin's inspect step. No API key, password, HTTP or application data is sent.
        inspection = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        inspection.check_hostname = False
        inspection.verify_mode = ssl.CERT_NONE
        try:
            leaf = peer(inspection)
        except OSError:
            raise ValueError('Could not inspect the storage certificate. Check its HTTPS address and port.') from None
        if not leaf:
            raise ValueError('The box did not present a certificate.')
        issuer = subprocess.check_output(['openssl', 'x509', '-inform', 'DER', '-noout', '-issuer', '-nameopt', 'RFC2253'],
                                         input=leaf, stderr=subprocess.DEVNULL, timeout=5).decode('ascii', 'backslashreplace')
        safe_issuer = ''.join(c if ' ' <= c <= '~' else '?' for c in issuer.strip())[:512]
        digest = hashlib.sha256(leaf).hexdigest().upper()
        print('Storage box:', address, '\nIssued by:', safe_issuer.removeprefix('issuer='), '\nSHA-256 fingerprint:',
              ':'.join(digest[i:i+2] for i in range(0, len(digest), 2)), file=output)
        print('Compare the fingerprint with the certificate shown by your storage box or its administrator. '
              'If it matches, type yes to trust it:', file=output, flush=True)
        if answer().strip() != 'yes':
            raise ValueError('Certificate not accepted. Nothing was started.')
        pem = ssl.DER_cert_to_PEM_cert(leaf).encode('ascii')
    else:
        pem = cached
        leaf = ssl.PEM_cert_to_DER_cert(pem.decode('ascii'))
    # Use ONLY the inspected leaf for this recheck, while still checking hostname and validity.
    verify = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    verify.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    verify.load_verify_locations(cadata=pem.decode('ascii'))
    changed = ('The storage certificate changed. Compare the new fingerprint on the box itself. '
               'If it matches, use Replace saved certificate or Add for other controller in Admin, '
               'or rerun the installer. Nothing was started.')
    try:
        if leaf != peer(verify):
            raise ValueError(changed)
    except ssl.SSLError as exc:
        if getattr(exc, 'verify_code', None) in {18, 19, 20, 21}:
            raise ValueError(changed) from None
        raise ValueError('Could not verify the exact storage certificate. Check the expiry date and hostname. Nothing was started.') from None
    except OSError:
        raise ValueError('Could not reconnect to verify the storage certificate. Nothing was started.') from None
    return pem
