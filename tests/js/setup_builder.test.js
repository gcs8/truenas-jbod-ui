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
