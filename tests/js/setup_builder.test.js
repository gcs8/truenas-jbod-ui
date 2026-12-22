const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const source = path.resolve(__dirname, '../../scripts/setup_builder/model.js');

test('the builder validates a storage address without contacting it', () => {
  assert.ok(fs.existsSync(source), 'missing offline setup generator');
  const {address} = require(source);
  assert.equal(address('nas.example.test:8443'), 'https://nas.example.test:8443');
  for (const bad of ['http://nas.example.test', 'https://name@nas.example.test', 'host/path',
    'host?password=x', 'host#frag', 'host:0', 'host:65536', 'abc\\def', 'foo bar', '']) {
    assert.throws(() => address(bad), /address/);
  }
});

test('ZIP has private Unix entries and round-trips UTF-8 and empty files', () => {
  const {zip} = require('../../scripts/setup_builder/zip.js');
  const {execFileSync} = require('node:child_process');
  const bytes = zip({'.env': '', 'config/config.yaml': 'name: café\n'});
  execFileSync(process.env.PYTHON || 'python3', ['-c', [
    'import io,sys,zipfile', 'z=zipfile.ZipFile(io.BytesIO(sys.stdin.buffer.read()))',
    'assert z.testzip() is None', 'assert z.read(".env") == b""',
    'assert z.read("config/config.yaml").decode() == "name: café\\n"',
    'assert all(i.external_attr >> 16 == 0o100600 for i in z.infolist())',
  ].join('\n')], {input: bytes});
});

test('network publication requires a login and any explicit proxy origin must be exact HTTPS', () => {
  const {defaults, validate} = require(source);
  const m = {platformDefault:'core', platforms:['core'], reserved:['./config'], secretBytes:64,
    defaults:{APP_UID:'10001', APP_GID:'10001', HISTORY_BIND_ADDRESS:'127.0.0.1'}};
  const o = {...defaults(m), host:'nas.example.test'};
  assert.equal(validate(m,o),'https://nas.example.test');
  for (const [props, field] of [[{access:'invalid'}, 'access'], [{access:'lan'}, 'basic'],
    [{basic:true, login:'reader', access:'lan', origin:'http://proxy.example.test'}, 'origin'], [{data:'./config'}, 'data'],
    [{data:'../old'}, 'data'], [{gid:'0'}, 'gid'], [{key:'x\ny'}, 'key']]) {
    assert.throws(() => validate(m,{...o,...props}), err => err.field === field);
  }
});

test('guided unpack instructions create a 0700 folder before extracting setup.zip', () => {
  const {defaults, build} = require(source);
  const m = {
    release: 'v0.24.0',
    version: 3,
    schemaVersion: 1,
    packageVersion: 3,
    image: `ghcr.io/gcs8/truenas-jbod-ui@sha256:${'0'.repeat(64)}`,
    platformDefault: 'core',
    platforms: ['core'],
    reserved: ['./config', './secrets'],
    secretBytes: 65536,
    sshPort: 22,
    sshKey: '/run/ssh/id_truenas',
    sshCommands: {core: []},
    profiles: {},
    defaults: {
      APP_UID: '10001',
      APP_GID: '10001',
      APP_BIND_ADDRESS: '0.0.0.0',
      HISTORY_BIND_ADDRESS: '127.0.0.1',
      APP_PORT: '8080',
      ADMIN_PORT: '8082',
      HISTORY_PORT: '8081',
    },
    fields: {
      TRUENAS_PLATFORM: ['truenas', 'platform'],
      TRUENAS_HOST: ['truenas', 'host'],
      TRUENAS_VERIFY_SSL: ['truenas', 'verify_ssl'],
    },
    compose: {
      services: {
        'enclosure-ui': {
          image: '',
          volumes: ['./data:/app/data', './config:/app/config:ro'],
          environment: {},
        },
      },
    },
    secretOverlay: {
      secrets: {truenas_api_key: {file: './secrets/truenas_api_key'}},
      services: {
        'enclosure-ui': {
          secrets: ['truenas_api_key'],
          environment: {TRUENAS_API_KEY_FILE: '/run/secrets/truenas_api_key'},
        },
      },
    },
    installer: {'install.sh': '#!/bin/sh\n'},
  };
  const opts = {...defaults(m), host: 'nas.example.test', trust: 'system', key: 'synthetic-fixture-only'};
  const {files, instructions} = build(m, opts, 'test-only');
  const expected = 'mkdir -m 700 jbod-install && unzip setup.zip -d jbod-install && cd jbod-install';
  assert.equal(instructions[1], expected);
  assert.ok(files['README.txt'].includes(expected));
});

test('first-use trust writes tls_pin_leaf only when the targeted release supports it', () => {
  const {defaults, build} = require(source);
  const base = {
    release: 'v0.24.0',
    version: 3,
    schemaVersion: 1,
    packageVersion: 3,
    image: `ghcr.io/gcs8/truenas-jbod-ui@sha256:${'0'.repeat(64)}`,
    platformDefault: 'core',
    platforms: ['core'],
    reserved: ['./config', './secrets'],
    secretBytes: 65536,
    sshPort: 22,
    sshKey: '/run/ssh/id_truenas',
    sshCommands: {core: []},
    profiles: {},
    defaults: {APP_UID: '10001', APP_GID: '10001', APP_BIND_ADDRESS: '0.0.0.0', HISTORY_BIND_ADDRESS: '127.0.0.1', APP_PORT: '8080', ADMIN_PORT: '8082', HISTORY_PORT: '8081'},
    fields: {TRUENAS_PLATFORM: ['truenas', 'platform'], TRUENAS_HOST: ['truenas', 'host'], TRUENAS_VERIFY_SSL: ['truenas', 'verify_ssl'], TRUENAS_TLS_CA_BUNDLE_PATH: ['truenas', 'tls_ca_bundle_path']},
    compose: {services: {'enclosure-ui': {image: '', volumes: ['./data:/app/data', './config:/app/config:ro'], environment: {}}}},
    secretOverlay: {secrets: {truenas_api_key: {file: './secrets/truenas_api_key'}}, services: {'enclosure-ui': {secrets: ['truenas_api_key'], environment: {TRUENAS_API_KEY_FILE: '/run/secrets/truenas_api_key'}}}},
    installer: {'install.sh': '#!/bin/sh\n'},
  };
  const older = build({...base, pinsLeaf: false}, {...defaults(base), host: 'nas.example.test', trust: 'first', key: 'fixture'}, 'tok');
  assert.equal('tls_pin_leaf' in older.settings.config.truenas, false);
  assert.doesNotMatch(older.files['config/config.yaml'], /tls_pin_leaf/);
  const newer = build({...base, pinsLeaf: true}, {...defaults(base), host: 'nas.example.test', trust: 'first', key: 'fixture'}, 'tok');
  assert.equal(newer.settings.config.truenas.tls_pin_leaf, true);
  assert.match(newer.files['config/config.yaml'], /tls_pin_leaf: true/);
});
