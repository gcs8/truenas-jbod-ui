"""Return the verified leaf, pin choice and any required TLS name without sending credentials."""
import hashlib
import socket
import ssl
import subprocess
from urllib.parse import urlsplit


def confirm_leaf(address, cached, answer, output, *, pins_leaf=False, truenas=False):
    url = urlsplit(address)
    if (url.scheme != 'https' or not url.hostname or url.username is not None or url.password is not None
            or url.query or url.fragment or url.path not in ('', '/') or url.port == 0):
        raise ValueError('Use the HTTPS name and port of your storage box.')

    def peer(context, name=url.hostname):
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        with socket.create_connection((url.hostname, url.port or 443), timeout=8) as raw:
            with context.wrap_socket(raw, server_hostname=name) as conn:
                return conn.getpeercert(binary_form=True)

    def describe(der):
        issuer = subprocess.check_output(['openssl', 'x509', '-inform', 'DER', '-noout', '-issuer', '-nameopt', 'RFC2253'],
                                         input=der, stderr=subprocess.DEVNULL, timeout=5).decode('ascii', 'backslashreplace')
        safe_issuer = ''.join(c if ' ' <= c <= '~' else '?' for c in issuer.strip())[:512]
        digest = hashlib.sha256(der).hexdigest().upper()
        print('Storage box:', address, '\nIssued by:', safe_issuer.removeprefix('issuer='), '\nSHA-256 fingerprint:',
              ':'.join(digest[i:i+2] for i in range(0, len(digest), 2)), file=output)

    if cached is None:
        default = ssl.create_default_context()
        try:
            leaf = peer(default)
        except ssl.SSLError:
            leaf = None
        except OSError:
            raise ValueError('Could not inspect the storage certificate. Check its HTTPS address and port.') from None
        if leaf:
            pinned = False
        else:
            pinned = True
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
            describe(leaf)
            print('Compare the fingerprint with the certificate shown by your storage box or its administrator. '
                  'If it matches, type yes to trust it:', file=output, flush=True)
            if answer().strip() != 'yes':
                raise ValueError('Certificate not accepted. Nothing was started.')
        pem = ssl.DER_cert_to_PEM_cert(leaf).encode('ascii')
    else:
        pinned = True
        pem = cached
        leaf = ssl.PEM_cert_to_DER_cert(pem.decode('ascii'))
    # Use ONLY the inspected leaf for this recheck, while still checking hostname and validity.
    verify = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    verify.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    verify.load_verify_locations(cadata=pem.decode('ascii'))
    actions = 'Replace saved certificate or Add for other controller' if pins_leaf else "Trust this server's certificate"
    changed = (f'The storage certificate changed. Compare the new fingerprint on the box itself. '
               f'If it matches, use {actions} in Admin, or rerun the installer. Nothing was started.')
    server_name = None
    try:
        try:
            checked = peer(verify)
        except ssl.SSLCertVerificationError as exc:
            # Only a name mismatch on a user-accepted TrueNAS leaf. OpenSSL must
            # verify localhost on that same leaf; the app must enforce the pin.
            if not (truenas and pins_leaf and pinned and exc.verify_code in {62, 64}):
                raise
            server_name = 'localhost'
            checked = peer(verify, server_name)
        if leaf != checked:
            if not pinned:
                raise ValueError('The storage certificate changed during setup. Rerun the installer. Nothing was started.')
            raise ValueError(changed)
    except ssl.SSLError as exc:
        if not pinned:
            raise ValueError('Could not verify the saved storage certificate without the host CA store. Nothing was started.') from None
        if getattr(exc, 'verify_code', None) in {18, 19, 20, 21}:
            raise ValueError(changed) from None
        raise ValueError('Could not verify the exact storage certificate. Check the expiry date and hostname. Nothing was started.') from None
    except OSError:
        raise ValueError('Could not reconnect to verify the storage certificate. Nothing was started.') from None
    if not pinned:
        describe(leaf)
        pin_note = ' without pinning' if pins_leaf else ''
        print(
            f"This computer trusts the certificate{pin_note}. Setup will check whether it can update config/storage-ca.pem. "
            'After a renewal, a certificate from a public CA keeps working; one from a CA only this host knows needs a rerun of ./install.sh.',
            file=output,
            flush=True,
        )
    return pem, pinned, server_name
