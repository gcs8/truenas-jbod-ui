"""Linux host preparation for a trusted, locally generated setup package. No network access."""
import getpass
import hashlib
import ipaddress
import importlib.util
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit
import warnings
from typing import NoReturn

ROOT = Path.cwd()
DEST = ROOT / 'installation'
RECEIPT = '.jbod-setup-v3'
BASE = {'.env', 'docker-compose.yml', 'config/config.yaml', 'README.txt', 'install.sh', 'setup/prepare.py',
        'setup/options.json', 'setup/storage_trust.py'}
SECRET_NAMES = {'truenas_api_key', 'truenas_api_password', 'admin_auth_password', 'history_refresh_token'}
SSH_KEY = 'config/ssh/id_truenas'


def refuse(reason) -> NoReturn:
    raise ValueError(reason)


def say(message):
    print(message, file=sys.stderr, flush=True)


def directory(path, *, private=False, root_owned=False):
    info = path.lstat()
    owners = {os.getuid(), 0} if root_owned else {os.getuid()}
    if not stat.S_ISDIR(info.st_mode) or info.st_uid not in owners or (
        private and info.st_mode & 0o077 or not private and info.st_mode & 0o022
    ):
        refuse('Use a private folder owned by your Docker user, not a link or shared writable folder.')


def ensure_directory(path):
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        directory(path)


def regular(path, *, private=False):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as handle:
        st = os.fstat(handle.fileno())
        if (not stat.S_ISREG(st.st_mode) or st.st_uid not in {0, os.getuid()} or st.st_nlink != 1
                or st.st_mode & (0o077 if private else 0o022) or st.st_size > 1024 * 1024):
            refuse('A setup file has an unsafe owner, type, size or permissions. Use a fresh private copy.')
        data = handle.read(1024 * 1024 + 1)
        if len(data) > 1024 * 1024:
            refuse('A setup file is too large.')
        return data


def validate_root():
    private_ancestor = False
    for parent in reversed(ROOT.parents):
        info = parent.lstat()
        if info.st_uid not in {0, os.getuid()} or (not private_ancestor and info.st_mode & 0o022 and not (
                info.st_uid == 0 and info.st_mode & stat.S_ISVTX)):
            refuse('Unpack setup.zip inside your own home folder, not in a shared writable location.')
        private_ancestor |= info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o700
    own = ROOT.lstat()
    if ROOT in (Path.home(), Path('/')) or own.st_uid != os.getuid() or (own.st_mode & 0o022 and not private_ancestor):
        refuse('Unpack setup.zip into a new private folder, not directly into your home or a shared folder.')
    folders = [ROOT]
    for name in ('config', 'setup', 'secrets', 'config/ssh'):
        p = ROOT / name
        if os.path.lexists(p):
            info = p.lstat()
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
                refuse('The package contains an unexpected folder or link. Unpack a fresh copy.')
            folders.append(p)
    return folders


def validate_package():
    manifest = regular(ROOT / 'manifest.json')
    doc = json.loads(manifest)
    hashes = doc['sha256']
    if doc['format_version'] != 3 or not isinstance(hashes, dict) or not BASE <= hashes.keys() <= (
            BASE | {'config/ssh/README.txt'}):
        refuse('This installer does not recognize the package format.')
    files = {}
    for name, expected in hashes.items():
        data = regular(ROOT / name)
        if hashlib.sha256(data).hexdigest() != expected:
            refuse('A downloaded file has changed. Unpack a fresh copy of setup.zip.')
        files[name] = data
    plan = json.loads(files['setup/options.json'])
    if plan['access'] not in ('local', 'lan') or plan['trust'] not in ('first', 'system', 'file', 'ssh'):
        refuse('Invalid certificate or network choice.')
    if doc.get('network_access') != plan['access'] or doc.get('certificate_trust') != plan['trust']:
        refuse('The network or certificate choice does not match the manifest.')
    for key in ('ssh', 'ca', 'backup'):
        if type(plan[key]) is not bool:
            refuse('Invalid package options.')
    if (type(plan['gid']) is not int or not 0 < plan['gid'] <= 2147483647
            or not isinstance(plan['secrets'], list) or not set(plan['secrets']) <= SECRET_NAMES):
        refuse('Invalid group or secret selection.')
    # Credentials have no content-derived fingerprint in the manifest, only an allowlisted presence record.
    secret_files = doc['secret_files']
    allowed_secrets = {'secrets/' + name for name in plan['secrets']}
    if not isinstance(secret_files, list) or any(not isinstance(p, str) or p not in allowed_secrets for p in secret_files):
        refuse('Invalid secret file list.')
    if len(set(secret_files)) != len(secret_files):
        refuse('Duplicate secret file in package.')
    for name in secret_files:
        files[name] = regular(ROOT / name, private=True)
    url = urlsplit(plan['url'])
    if (url.scheme not in {'http', 'https'} or not url.hostname or url.username is not None or url.password is not None
            or url.path or url.query or url.fragment or not re.fullmatch(r'[a-zA-Z0-9.:/\[\]-]+', plan['url'])):
        refuse('Invalid browser address in the package.')
    return hashlib.sha256(manifest).hexdigest().encode(), files, plan


def prompt(label):
    if not sys.stdin.isatty():
        refuse('A password or key is missing. Run ./install.sh in an interactive terminal.')
    # Never fall back to an echoed read on an unsupported terminal.
    warnings.simplefilter('error', getpass.GetPassWarning)
    value = getpass.getpass(label + ' (typing is hidden): ')
    if not value.strip() or len(value.encode()) > 65536 or '\x00' in value:
        refuse('The secret must be nonempty and fit on one line.')
    return value.encode()


def publish(path, data):
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


# Only this fixed permission routine is elevated. Package paths are not interpreted as commands.
# The child inherits the installation directory as cwd. Verify its identity before opening fixed children.
BACKUP_PERMISSIONS = r"""
import os, stat, sys
uid, gid = int(os.environ['SUDO_UID']), int(sys.argv[1])
if not 0 < gid <= 2147483647 or uid == 0:
    sys.exit('Backup setup needs a non-root Docker operator and a positive shared group.')
rootfd = os.open('.', os.O_RDONLY | os.O_DIRECTORY)
root = os.fstat(rootfd)
if (root.st_dev, root.st_ino) != tuple(map(int, sys.argv[2:])):
    sys.exit('Backup setup was started in a different folder.')
if not stat.S_ISDIR(root.st_mode) or root.st_uid != uid or stat.S_IMODE(root.st_mode) != 0o700:
    sys.exit('Backup setup refused a folder outside the private installation.')
def prepare(parent, name, owner, group, mode, directory=True):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_DIRECTORY if directory else 0)
    fd = os.open(name, flags, dir_fd=parent)
    st = os.fstat(fd)
    if ((not directory and (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1)) or st.st_dev != root.st_dev):
        sys.exit('Backup setup refused an unexpected file or mount.')
    # Admin replaces the file as root. Verify its type above, but keep its owner.
    if name == 'config.yaml' and st.st_uid == 0 and not st.st_mode & 0o022:
        return fd
    if (st.st_uid, st.st_gid, stat.S_IMODE(st.st_mode)) != (owner, group, mode):
        regroup = (parent == rootfd and owner == st.st_uid == 0 and group == gid
                   and mode in (0o2750, 0o2770) and stat.S_IMODE(st.st_mode) == mode)
        if not regroup and (st.st_uid != uid or st.st_mode & 0o022):
            sys.exit('Backup setup refused to change an existing owner or writable path.')
        os.fchown(fd, owner, group)
        os.fchmod(fd, mode)
    return fd
config = prepare(rootfd, 'config', uid, gid, 0o750)
prepare(config, 'config.yaml', uid, gid, 0o640, False)
secret = prepare(config, 'backup-secrets', 0, 0, 0o700)
prepare(secret, 'archive-passphrase', 0, 0, 0o600, False)
prepare(rootfd, 'backups', 0, 0, 0o700)
for name in ('backup-api', 'backup-journal', 'backup-status'):
    prepare(rootfd, name, 0, gid, 0o2750 if name == 'backup-status' else 0o2770)
"""


def backups(gid):
    folder = DEST / 'config/backup-secrets'
    for d in (folder, *(DEST / n for n in ('backups', 'backup-api', 'backup-journal', 'backup-status'))):
        if not os.path.lexists(d):
            d.mkdir(mode=0o700)
        elif not stat.S_ISDIR(d.lstat().st_mode):
            refuse('Expected a backup directory, not a file or link.')
    if folder.lstat().st_uid == os.getuid():
        directory(folder, private=True)
        secret = folder / 'archive-passphrase'
        if not os.path.lexists(secret):
            value = prompt('Choose a backup passphrase and keep a separate copy')
            if prompt('Enter the same backup passphrase again') != value:
                refuse('The passphrases did not match. Run the installer again; nothing was started.')
            publish(secret, value)
        elif not regular(secret, private=True):
            refuse('The existing backup passphrase file is empty.')
    say('Preparing private encrypted-backup folders. sudo may ask for your Linux password.')
    identity = DEST.lstat()
    subprocess.run(['sudo', '--', '/usr/bin/python3', '-I', '-S', '-c', BACKUP_PERMISSIONS, str(gid),
                    str(identity.st_dev), str(identity.st_ino)], cwd=DEST, check=True)


def lan_settings(output, plan):
    # Ask the local kernel which source address reaches the default network; this sends no packets.
    try:
        result = subprocess.check_output(['ip', '-j', '-4', 'route', 'get', '192.0.2.1'], timeout=5)
        ip = ipaddress.IPv4Address(json.loads(result)[0]['prefsrc'])
        if ip.is_loopback or ip.is_unspecified or ip.is_multicast or ip.is_link_local:
            raise ValueError
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError):
        refuse('Could not identify the LAN address. Check the Linux network settings and install iproute2, then retry.')
    marker = b'docker-host.invalid'
    replacement = str(ip).encode('ascii')
    # Change only the three known environment fields and the UI's public_origin, never appliance endpoints or secrets.
    output['.env'] = b''.join(line.replace(marker, replacement, 1) if line.startswith((
        b'APP_PUBLIC_ORIGIN=http://docker-host.invalid:', b'ADMIN_PUBLIC_ORIGIN=http://docker-host.invalid:',
        b'ADMIN_ALLOWED_HOSTS=docker-host.invalid\n')) else line
        for line in output['.env'].splitlines(keepends=True))
    output['config/config.yaml'] = b''.join(line.replace(marker, replacement)
        if line.startswith(b'  public_origin: "http://docker-host.invalid:') else line
        for line in output['config/config.yaml'].splitlines(keepends=True))
    return plan['url'].replace('http://docker-host.invalid:', f'http://{ip}:')


def check_saved_file(name, target):
    # Admin can save a root-owned file that the Docker user cannot open.
    info = target.lstat()
    unsafe = info.st_uid not in {0, os.getuid()} or info.st_mode & (0o077 if name.startswith('secrets/') else 0o022)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or (name != SSH_KEY and unsafe):
        refuse('Check the owner and permissions of ' + name + '. Use a regular file, not a link.')
    if name not in ('config/config.yaml', SSH_KEY) and info.st_size > 1024 * 1024:
        refuse('A setup file is too large.')
    if not info.st_size and name != SSH_KEY:
        refuse(name + ' is empty. Restore your saved copy before starting.')


def deployment_choices(data):
    # Compose reads the original bytes. Inspect only simple settings needed for safety and messages.
    env = {}
    for line in data.decode('utf-8-sig').splitlines():
        key, _, value = re.sub(r'^export[ \t]+', '', line.strip()).partition('=')
        key = key.strip()
        if key.startswith(('DOCKER_', 'COMPOSE_')) and key != 'COMPOSE_PROFILES':
            refuse('Remove Docker control settings from installation/.env. The installer kept your file.')
        if key not in {'COMPOSE_PROFILES', 'APP_UID', 'APP_GID', 'APP_PORT', 'APP_PUBLIC_ORIGIN',
                       'ADMIN_PORT', 'ADMIN_AUTH_MODE', 'ADMIN_BIND_ADDRESS', 'JBOD_UI_IMAGE'}:
            continue
        match = re.fullmatch(r"""(['"]?)([a-zA-Z0-9._:/@,\[\]-]*)\1(?:\s+#.*)?""", value.strip())
        if not match or (key in {'APP_UID', 'APP_GID', 'APP_PORT', 'ADMIN_PORT'} and match[2] and not match[2].isdigit()):
            refuse(f'Use a single plain value for {key} in installation/.env. Your file was not changed.')
        if key == 'APP_PUBLIC_ORIGIN' and match[2] and not re.fullmatch(r'https?://[a-zA-Z0-9.:\[\]-]+', match[2]):
            refuse('Use an HTTP or HTTPS address without a login for APP_PUBLIC_ORIGIN in installation/.env.')
        env[key] = match[2]
    if ('admin' in env.get('COMPOSE_PROFILES', '').split(',') and env.get('ADMIN_AUTH_MODE') != 'basic'
            and env.get('ADMIN_BIND_ADDRESS') != '127.0.0.1'):
        refuse('Admin has no password. Set ADMIN_BIND_ADDRESS to 127.0.0.1 in installation/.env before starting it.')
    return env


def prepare(force):
    folders = validate_root()
    identity, files, plan = validate_package()
    # Info-ZIP uses the caller's umask for implicit directories. Change modes only after verifying a whole package.
    for folder in folders:
        os.chmod(folder, 0o700)
    output = {n: files[n] for n in ('.env', 'docker-compose.yml', 'config/config.yaml')}
    url = lan_settings(output, plan) if plan['access'] == 'lan' else plan['url']
    for name in plan['secrets']:
        path = 'secrets/' + name
        output[path] = files.get(path)
    env = deployment_choices(output['.env'])
    fresh = not os.path.lexists(DEST)
    if fresh:
        # publish() creates the key as this user with mode 0600.
        if plan['ssh'] and int(env['APP_UID']) != os.getuid():
            refuse('The app cannot read your private SSH key. In Advanced settings set App user ID (APP_UID) '
                   f'to {os.getuid()}. Shared group ID (APP_GID) can stay as it is. Download and unpack a new package.')
        DEST.mkdir(mode=0o700)
        publish(DEST / RECEIPT, identity)
    else:
        directory(DEST, private=True)
        if not (DEST / RECEIPT).is_file() or regular(DEST / RECEIPT, private=True) != identity:
            refuse('An unrelated installation already exists here. Use a new empty folder; --force cannot adopt it.')
    # Docker would follow a replaced bind source. Reject links before allowing any start or repair.
    for mount in plan['mounts']:
        if not (re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,60}', mount) or mount in {'config/ssh', 'config/backup-secrets'}):
            refuse('Invalid bind folder in the setup package.')
        path = DEST / mount
        for child in (path.parent, path):
            if os.path.lexists(child) and not stat.S_ISDIR(child.lstat().st_mode):
                refuse('An installation folder is no longer a directory. No components were started.')
    for n in ('config', 'config/ssh', 'secrets'):
        ensure_directory(DEST / n)
    for name in (['config/storage-ca.pem'] if plan['ca'] else []) + ([SSH_KEY, 'config/ssh/known_hosts'] if plan['ssh'] else []):
        if name.startswith('config/ssh/') and os.path.lexists(DEST / name):
            check_saved_file(name, DEST / name)
            continue
        try:
            output[name] = regular(ROOT / name)
        except FileNotFoundError:
            refuse('Before installing, place the required file at ' + name + '.')
        if not output[name]:
            refuse('The required file is empty: ' + name)
        if name == SSH_KEY and (ROOT / name).lstat().st_mode & stat.S_IRWXO:
            say('Check who can read the original SSH key. The installed copy will be private.')
    if os.path.lexists(DEST / '.env'):
        del output['.env']
        env = deployment_choices(regular(DEST / '.env'))
    reconfirmed_leaf = False
    user_config, templates = False, ()
    storage_leaf = None
    storage_pinned = False
    managed_ca = DEST / '.managed-storage-ca.sha256'
    managed_ca_digest = leaf_digest = None
    if plan['trust'] == 'first':
        spec = importlib.util.spec_from_file_location('storage_trust', ROOT / 'setup/storage_trust.py')
        if not spec or not spec.loader:
            refuse('Missing certificate inspection helper. Unpack the full download.')
        trust = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(trust)
        witness = DEST / '.accepted-storage.pem'
        cached = regular(witness, private=True) if os.path.lexists(witness) else None
        managed_ca_digest = regular(managed_ca, private=True) if os.path.lexists(managed_ca) else None
        base_config = output['config/config.yaml']
        unpinned_config = b''.join(
            line for line in base_config.splitlines(keepends=True)
            if line.strip() != b'tls_pin_leaf: true'
        )
        pins_leaf = base_config != unpinned_config
        factory_config = base_config.replace(
            b'  tls_pin_leaf: true\n', b'  tls_pin_leaf: true\n  tls_server_name: localhost\n', 1)

        cfg = DEST / 'config/config.yaml'
        saved = None
        if os.path.lexists(cfg):
            check_saved_file('config/config.yaml', cfg)
            info = cfg.lstat()
            if info.st_uid == os.getuid() and info.st_size <= 1024 * 1024 and os.access(cfg, os.R_OK):
                saved = regular(cfg)
        templates = (base_config, factory_config) if managed_ca_digest is None else (unpinned_config,)
        user_config = os.path.lexists(cfg) and saved not in templates

        def prompt_answer():
            if not sys.stdin.isatty():
                refuse('Run ./install.sh in a terminal to check and accept the storage certificate.')
            return input()

        try:
            storage_leaf, storage_pinned, server_name = trust.confirm_leaf(
                plan['storage'], cached, prompt_answer, sys.stderr, pins_leaf=pins_leaf,
                truenas=plan.get('platform') in ('core', 'scale'),
            )
        except ValueError as exc:
            if cached is None:
                raise
            if not user_config:
                refuse(f'{exc} If you have independently confirmed a legitimate rotation, delete only '
                       'installation/.accepted-storage.pem and rerun ./install.sh to review the new fingerprint.')
            say('Check the storage certificate in Admin. Your saved certificate and settings were kept.')
            storage_leaf, storage_pinned, server_name = cached, True, None
        reconfirmed_leaf = cached is None
        leaf_digest = hashlib.sha256(storage_leaf).hexdigest().encode('ascii')
        # A pin added by hand must not silently follow a CA renewal.
        if (user_config and reconfirmed_leaf and leaf_digest != managed_ca_digest
                and (saved is None or re.search(rb'tls_pin_leaf(?!\s*:\s*false\b)', saved, re.I))):
            say('Check the new certificate in Admin; setup kept the saved certificate.')
            leaf_digest, storage_pinned = managed_ca_digest, False
        else:
            output['config/storage-ca.pem'] = storage_leaf
        if storage_pinned:
            output[witness.name] = storage_leaf
            if server_name:
                say('The certificate names localhost. The app will check that name and the fingerprint at your storage address.')
                output['config/config.yaml'] = factory_config
        else:
            output['config/config.yaml'] = unpinned_config
    # Decide all conflicts before changing any managed file. Never replace state or a backup passphrase.
    writes = {}
    for name, data in output.items():
        target = DEST / name
        if os.path.lexists(target):
            if name.startswith(('secrets/', 'config/ssh/')) or name == 'config/config.yaml':
                check_saved_file(name, target)
                if name != 'config/config.yaml':
                    continue
                # Only a certificate rotation can require changing the original
                # pin setting. Never restore the template over an Admin save.
                if not reconfirmed_leaf or user_config or (not storage_pinned and leaf_digest == managed_ca_digest):
                    continue
            previous = regular(target)
            if previous == data:
                continue
            installer_config_change = (
                name == 'config/config.yaml' and reconfirmed_leaf
                and previous in templates
            )
            if name == 'config/config.yaml' and not installer_config_change:
                refuse('An installed file has changed. Review the new storage certificate in Admin. Your settings were kept.')
            installer_ca_change = (
                name == 'config/storage-ca.pem' and reconfirmed_leaf
                and (managed_ca_digest is None or hashlib.sha256(previous).hexdigest().encode('ascii') == managed_ca_digest)
            )
            if user_config and name == 'config/storage-ca.pem' and not installer_ca_change:
                say('Check the storage certificate in Admin. Your edited certificate file was kept.')
                leaf_digest = managed_ca_digest
                continue
            if not force and not installer_config_change and not installer_ca_change:
                refuse('An installed file has changed. Keep it, or run ./install.sh --force to restore files from this same package.')
        writes[name] = data
    for n, data in writes.items():
        if data is None:
            data = prompt({'truenas_api_key':'Enter your storage API key', 'truenas_api_password':'Enter your storage API password',
                           'admin_auth_password':'Choose a UI login password'}[Path(n).name])
        publish(DEST / n, data)
    if plan['trust'] == 'first':
        if storage_pinned:
            managed_ca.unlink(missing_ok=True)
        elif managed_ca_digest != leaf_digest:
            publish(managed_ca, leaf_digest)
    if plan['ssh']:
        key = (DEST / SSH_KEY).lstat()
        uid, gid = int(env.get('APP_UID') or 10001), int(env.get('APP_GID') or 10001)
        if (not key.st_size or key.st_uid not in (0, uid) or key.st_mode & (stat.S_IRWXO | stat.S_IWGRP)
                or (key.st_mode & stat.S_IRGRP and key.st_gid != gid)):
            say('Check the SSH key in Admin. Use the app owner (APP_UID) and limit reading to that user or '
                'the shared group (APP_GID). Setup kept the key and will continue.')
    if plan['backup']:
        backups(int(env.get('APP_GID') or 10001))
    origin = env.get('APP_PUBLIC_ORIGIN') or url
    url = (f"http://{urlsplit(url).hostname}:{env['APP_PORT']}"
           if origin == url and url.startswith('http://') and env.get('APP_PORT') else origin)
    print(f'Your enclosure UI is ready. Open {url} and look for your disks.')
    port = int(env.get('ADMIN_PORT') or 8082)
    if 'admin' in env.get('COMPOSE_PROFILES', '').split(',') and env.get('ADMIN_BIND_ADDRESS') == '127.0.0.1':
        if env.get('ADMIN_AUTH_MODE') != 'basic':
            print(f'Admin at http://127.0.0.1:{port} is only on this computer. It has no password, so anyone who can '
                  'use this computer can control Docker through Admin. In installation/.env set ADMIN_AUTH_MODE=basic, '
                  'put your login name in ADMIN_AUTH_USERNAME and your password in ADMIN_AUTH_PASSWORD, then run ./install.sh again.')
        print(f'To open Admin remotely, run this on your computer (replace USER and DOCKER-HOST):\n'
              f'ssh -N -L {port}:127.0.0.1:{port} USER@DOCKER-HOST\nThen open http://127.0.0.1:{port}.')


if __name__ == '__main__':
    try:
        os.umask(0o077)
        prepare(sys.argv[1:] == ['--force'])
    except (EOFError, OSError, KeyError, TypeError, subprocess.SubprocessError, getpass.GetPassWarning):
        sys.exit('Could not read or prepare the package. Check the files, permissions and any required sudo access.')
    except UnicodeDecodeError:
        sys.exit('Check installation/.env and the setup files. Save them as UTF-8 and run ./install.sh again.')
    except ValueError as exc:
        sys.exit(str(exc))
