const SetupPackage = (() => {
  const sshOnly = p => p === 'linux' || p === 'esxi';
  function invalid(field, message) { throw Object.assign(new Error(message), {field}); }
  function address(raw) {
    const fail = () => invalid('host', 'Enter a storage address such as nas.example.test or https://nas.example.test:8443. Leave out paths and passwords.');
    const text = String(raw).trim();
    if (!/^(?:https:\/\/)?(?:[a-z\d.-]+|\[[a-f\d:]+\])(?::\d+)?\/?$/i.test(text)) fail();
    let url;
    try { url = new URL(text.includes('://') ? text : `https://${text}`); } catch { fail(); }
    if (!url.hostname || url.port === '0' || url.protocol !== 'https:') fail();
    return url.origin;
  }
  function defaults(m) {
    const d = m.defaults;
    return {platform:m.platformDefault, host:'', key:'', apiUser:'', history:false, admin:false, adminLan:false, backup:false,
      updates:'release', access:'local', uid:d.APP_UID, gid:d.APP_GID, basic:false, login:'operator', password:'', origin:'',
      trust:'first', ssh:false, sshUser:'', profile:'', data:'./data'};
  }
  function validate(m, o) {
    if (!m.platforms.includes(o.platform)) invalid('platform', 'Choose a storage system from the list.');
    const host = address(o.host);
    const ssh = sshOnly(o.platform) || o.ssh;
    const name = /^[a-zA-Z0-9_][\w.@-]{0,127}$/;
    if (o.platform === 'quantastor' && !name.test(o.apiUser)) invalid('apiUser', 'Enter the name of your storage API account.');
    if (ssh && !name.test(o.sshUser)) invalid('sshUser', 'Enter the read-only SSH account name.');
    if (o.profile && (!sshOnly(o.platform) || !(Object.hasOwn(m.profiles, o.profile)))) invalid('profile', 'Choose a listed chassis for this SSH system.');
    if (!['release', 'latest'].includes(o.updates)) invalid('updates', 'Choose a release update policy.');
    if (!['local','lan'].includes(o.access)) invalid('access', 'Choose who can see the app.');
    if (!['first','file','system'].includes(o.trust)) invalid('trust', 'Choose how to check the storage certificate.');
    if ((o.access === 'lan' || o.admin) && !o.basic) invalid('basic', 'Turn on the password for network access or the maintenance UI.');
    if (o.basic && !name.test(o.login)) invalid('login', 'Enter a UI login name using letters, numbers, dots, dashes or underscores.');
    if (o.origin) {
      let origin;
      try { origin = address(o.origin); } catch { /* report this field rather than the appliance */ }
      if (origin !== o.origin) invalid('origin', 'Enter the exact HTTPS browser origin, without a path or trailing slash.');
    }
    for (const k of ['uid','gid']) if (!/^[1-9]\d{0,9}$/.test(o[k]) || +o[k] > 2147483647) invalid(k, 'Use a positive numeric account or group ID.');
    if (!/^\.\/[A-Za-z0-9][\w-]{0,60}$/.test(o.data) || m.reserved.includes(o.data)) invalid('data', 'Use a separate folder name such as ./state. Do not reuse another service folder.');
    for (const k of ['key','password']) if (/[\x00\r\n]/.test(o[k]) || new TextEncoder().encode(o[k]).length > m.secretBytes)
      invalid(k, 'Use a single-line credential within the supported size limit.');
    return host;
  }
  // This package only emits JSON-compatible YAML. Quote every scalar string, including interpolation expressions.
  function yaml(value, indent = '') {
    if (!value || typeof value !== 'object' || Array.isArray(value) || !Object.keys(value).length) return JSON.stringify(value);
    return Object.entries(value).map(([key, val]) => {
      const label = /^[\w.-]+$/.test(key) ? key : JSON.stringify(key);
      const nested = val && typeof val === 'object' && !Array.isArray(val) && Object.keys(val).length;
      return indent + label + ':' + (nested ? '\n' : ' ') + yaml(val, indent + '  ');
    }).join('\n');
  }
  function build(m, o, historyToken) {
    const host = validate(m, o), files = {}, pending = [], prep = [];
    const chosen = ['enclosure-ui', ...(o.history ? ['enclosure-history'] : []), ...(o.admin ? ['enclosure-admin'] : []),
      ...(o.backup ? ['enclosure-backup-scheduler'] : [])];
    const services = structuredClone(m.compose.services);
    const image = o.updates === 'latest' ? m.image.split('@')[0] + ':latest' : m.image;
    const compose = {services, volumes:m.compose.volumes}, env = {JBOD_UI_IMAGE:image};
    for (const s of Object.values(services)) {
      s.image = '${JBOD_UI_IMAGE:-' + image + '}';
      s.volumes = s.volumes.map(v => v.replace(/^\.\/data:/, o.data + ':'));
    }
    const profiles = chosen.flatMap(n => services[n].profiles || []);
    const lan = o.access === 'lan', bind = lan ? m.defaults.APP_BIND_ADDRESS : m.defaults.HISTORY_BIND_ADDRESS;
    const adminLan = o.admin && lan && o.adminLan === true;
    const loopback = m.defaults.HISTORY_BIND_ADDRESS;
    const browserHost = lan ? 'docker-host.invalid' : bind;
    Object.assign(env, {COMPOSE_PROFILES:profiles.join(','), APP_BIND_ADDRESS:bind, APP_UID:o.uid, APP_GID:o.gid,
      ADMIN_BIND_ADDRESS:adminLan ? bind : loopback, HISTORY_BIND_ADDRESS:m.defaults.HISTORY_BIND_ADDRESS, ADMIN_ALLOWED_HOSTS:browserHost});
    const uiUrl = o.origin || `http://${browserHost}:${m.defaults.APP_PORT}`;
    env.APP_PUBLIC_ORIGIN = uiUrl;
    function secret(name, value) {
      const overlay = m.secretOverlay, spec = overlay.secrets[name];
      (compose.secrets ||= {})[name] = spec;
      for (const [n,s] of Object.entries(services)) {
        const source = overlay.services[n];
        if (!source?.secrets.includes(name)) continue;
        (s.secrets ||= []).push(name);
        const [key, path] = Object.entries(source.environment).find(([,v]) => v.endsWith('/' + name));
        s.environment[key] = path;
      }
      const file = spec.file.replace(/^\.\//, '');
      if (value) files[file] = value; else pending.push(file);
    }
    const config = {app:{public_origin:uiUrl}};
    function setting(variable, value) {
      const [section, field] = m.fields[variable]; (config[section] ||= {})[field] = value;
    }
    setting('TRUENAS_PLATFORM', o.platform); setting('TRUENAS_HOST', host); setting('TRUENAS_VERIFY_SSL', true);
    if (!sshOnly(o.platform)) {
      if (o.platform === 'quantastor') { setting('TRUENAS_API_USER', o.apiUser); secret('truenas_api_password', o.key); }
      else secret('truenas_api_key', o.key);
      env.TRUENAS_VERIFY_SSL = 'true';
      if (o.trust !== 'system') {
        env.TRUENAS_TLS_CA_BUNDLE_PATH = '/app/config/storage-ca.pem';
        setting('TRUENAS_TLS_CA_BUNDLE_PATH', env.TRUENAS_TLS_CA_BUNDLE_PATH);
        if (o.trust === 'first' && m.pinsLeaf) config.truenas.tls_pin_leaf = true;
        prep.push(o.trust === 'file' ? 'Copy your trusted certificate authority file to config/storage-ca.pem.' : 'Before a manual startup, place the independently verified storage certificate in config/storage-ca.pem. The installer does this interactively.');
      }
    }
    if (o.ssh || sshOnly(o.platform)) {
      const explicitPort = /:(\d+)\/?$/.exec(o.host.trim());
      setting('SSH_PORT', sshOnly(o.platform) && explicitPort ? Number(explicitPort[1]) : m.sshPort);
      setting('SSH_ENABLED', true); setting('SSH_HOST', new URL(host).hostname.replace(/^\[|\]$/g,'')); setting('SSH_USER', o.sshUser);
      setting('SSH_STRICT_HOST_KEY_CHECKING', true); setting('SSH_KNOWN_HOSTS_PATH', '/run/ssh/known_hosts');
      setting('SSH_COMMANDS_JSON', m.sshCommands[o.platform]);
      prep.push(`Put the read-only account's private key in config/ssh/${m.sshKey.split('/').pop()} (mode 0600). Put its independently verified server key in config/ssh/known_hosts. Do not grant hardware control commands.`);
      if (o.profile) {
        config.systems = [{id:'default', default_profile_id:o.profile, truenas:config.truenas, ssh:config.ssh}];
        delete config.truenas; delete config.ssh;
      }
    }
    if (o.basic) { env.ADMIN_AUTH_MODE = 'basic'; env.ADMIN_AUTH_USERNAME = o.login; secret('admin_auth_password', o.password); }
    env.ADMIN_AUTO_STOP_SECONDS = '0';
    env.ADMIN_PUBLIC_ORIGIN = `http://${adminLan ? browserHost : loopback}:${m.defaults.ADMIN_PORT}`;
    if (services['enclosure-history']) {
      env.HISTORY_PUBLIC_ORIGIN = `http://${env.HISTORY_BIND_ADDRESS}:${m.defaults.HISTORY_PORT}`;
      env.HISTORY_REFRESH_AUTH_MODE = 'token'; secret('history_refresh_token', historyToken);
    }
    if (o.backup) {
      env.BACKUP_CONFIG_ENABLED = 'true'; env.BACKUP_FULL_ENABLED = 'false';
      env.BACKUP_ARCHIVE_PASSPHRASE_FILE = '/run/backup-secrets/archive-passphrase';
      prep.push('Save a long backup passphrase separately. Without it, archives cannot be restored. Keep a separate copy of appliance credentials and SSH keys.');
      pending.push('config/backup-secrets/archive-passphrase');
    }
    if (lan) prep.push('For a manual install, replace docker-host.invalid in .env and config/config.yaml with the Docker host LAN address before starting. Keep the login inside a trusted network or encrypted VPN.');
    const manual = [`These are alternative steps for a new install without the script. Do not run them on top of an installation. To use the installer on a remote Docker host, see the SSH tunnel tip below.`,
      'umask 077 && mkdir "$HOME/jbod-install" && cd "$HOME/jbod-install" && unzip "$HOME/setup.zip"',
      ...prep];
    if (o.ssh || sshOnly(o.platform)) manual.splice(2, 0, 'mkdir -p config/ssh');
    for (const file of pending) manual.push(`mkdir -p ${file.slice(0,file.lastIndexOf('/'))} && (set -C; read -rsp 'Value for ${file}: ' value && test -n "$value" && printf '%s' "$value" > ${file}) && printf '\\n'`);
    if (o.backup) manual.push(`sudo install -d -o 0 -g 0 -m 0700 backups config/backup-secrets &&
sudo chown 0:0 config/backup-secrets/archive-passphrase &&
sudo chmod 0600 config/backup-secrets/archive-passphrase &&
sudo chgrp ${o.gid} config config/config.yaml &&
sudo chmod 0750 config && sudo chmod 0640 config/config.yaml &&
sudo install -d -o 0 -g ${o.gid} -m 2770 backup-journal backup-api &&
sudo install -d -o 0 -g ${o.gid} -m 2750 backup-status`);
    manual.push('After the files above are in place, validate and start:', 'docker compose config --quiet',
      'docker compose pull && docker compose up -d', 'docker compose ps', `Open ${uiUrl} in your browser. Look for the selected system and its disks.`,
      ...(!lan ? [`Using a remote Docker host? From your own computer, forward the UI port over SSH: ssh -N -L ${m.defaults.APP_PORT}:${bind}:${m.defaults.APP_PORT} USER@DOCKER-HOST. Replace USER and DOCKER-HOST with your Linux login and Docker host address, then open http://127.0.0.1:${m.defaults.APP_PORT}.`] : []),
      ...(o.admin ? [`Admin keeps running until you stop it. To stop it by itself, set ADMIN_AUTO_STOP_SECONDS in .env, for example 3600 for one hour. Remove admin from COMPOSE_PROFILES when you no longer need it.`,
        ...(adminLan ? ['Admin is published on the LAN. Use an encrypted VPN or HTTPS for sign-in.'] :
          [`For remote Admin, run this on your own computer: ssh -N -L ${m.defaults.ADMIN_PORT}:${loopback}:${m.defaults.ADMIN_PORT} USER@DOCKER-HOST. Replace USER and DOCKER-HOST, then open ${env.ADMIN_PUBLIC_ORIGIN}.`])] : []),
      ...(!sshOnly(o.platform) && o.trust === 'first' ? ["If your storage certificate changes, first confirm its new fingerprint independently. For a legitimate rotation, delete only installation/.accepted-storage.pem in the extracted folder and rerun ./install.sh. Compare the new fingerprint before typing yes."] : []),
      ...(o.history ? ['Open History after the first collection to check for temperature samples.'] : []),
      'If disks are missing, check the storage address, credentials, and certificate trust. Keep the zip private; it is not encrypted.');
    const needsSsh = o.ssh || sshOnly(o.platform), needsCa = o.trust === 'file' && !sshOnly(o.platform);
    const instructions = [
      'Copy setup.zip to a private folder on your Linux Docker host, not the storage box. Start where there is no jbod-install folder.',
      'mkdir -m 700 jbod-install && unzip setup.zip -d jbod-install && cd jbod-install',
      ...(needsCa ? ['Put the trusted certificate for your storage box in config/storage-ca.pem. This lets the UI verify the connection.'] : []),
      ...(needsSsh ? [`Put your read-only SSH key in config/ssh/${m.sshKey.split('/').pop()} and the verified host key in config/ssh/known_hosts. Do not grant hardware control commands.`] : []),
      './install.sh',
      'Open the address the installer prints and look for your disks.'
    ];
    Object.assign(files, m.installer);
    files['setup/options.json'] = JSON.stringify({url:uiUrl, platform:o.platform, gid:Number(o.gid), ssh:needsSsh, ca:needsCa,
      admin_tunnel_port:o.admin && !adminLan ? Number(m.defaults.ADMIN_PORT) : null,
      backup:o.backup, access:o.access, updates:o.updates, image, trust:sshOnly(o.platform) ? 'ssh' : o.trust, storage:host, secrets:Object.keys(compose.secrets || {}),
      mounts:[...new Set(Object.values(services).flatMap(s => s.volumes.filter(v => v.startsWith('./')).map(v => v.split(':')[0].slice(2))))]}, null, 2) + '\n';
    if (needsSsh) files['config/ssh/README.txt'] = `Place your read-only private key (${m.sshKey.split('/').pop()}, mode 0600) and verified known_hosts here before running install.sh. No hardware control commands.\n`;
    files['docker-compose.yml'] = yaml(compose) + '\n';
    const choices = `# Browser access: ${o.access}. Storage certificate: ${sshOnly(o.platform) ? 'SSH only' : o.trust}.\n`;
    files['config/config.yaml'] = choices + '# Credentials are mounted separately; do not paste them here.\n' + yaml(config) + '\n';
    files['.env'] = choices + '# Optional components. An empty list starts only the enclosure UI.\n' + Object.entries(env).map(([k,v]) => `${k}=${v}`).join('\n') + '\n';
    files['README.txt'] = `TrueNAS JBOD UI ${m.release} | Setup builder ${m.version}\n\n` + instructions.map((text,i) => `${i+1}. ${text}`).join('\n\n')
      + `\n\nImage: ${image}\n${o.updates === 'latest' ? 'Any pull can change the version without review.' : 'Docker pulls the exact recorded release image.'}\n`
      + '\nKeep the zip private. The installer needs Bash, Python 3, Docker Engine and Docker Compose with --wait on Linux. '
      + 'For backups it asks for a passphrase and sudo permission to set ownership. Do not run the installer itself with sudo. '
      + 'Run ./install.sh again to retry. Even with --force, your saved systems, keys and passwords stay in place.\n'
      + 'In installation/.env, JBOD_UI_IMAGE selects the version. To add Admin or History, add admin or history to COMPOSE_PROFILES, separated by commas. Run ./install.sh again.\n'
      + (!o.basic ? `Admin added later is only on this computer at ${env.ADMIN_PUBLIC_ORIGIN}. It has no password, so anyone who can use this computer can control Docker through Admin. In installation/.env set ADMIN_AUTH_MODE=basic and put your login name in ADMIN_AUTH_USERNAME and your password in ADMIN_AUTH_PASSWORD before starting Admin.\n` : '')
      + '\nDoing it by hand / remote Docker host\n\n' + manual.join('\n\n') + '\n';
    return {files, instructions, manual, profiles, uiUrl, settings:{environment:env, config, services:chosen, secrets:Object.keys(compose.secrets || {})}};
  }
  return {defaults, validate, build, address, sshOnly};
})();
if (typeof module !== 'undefined') module.exports = SetupPackage;
