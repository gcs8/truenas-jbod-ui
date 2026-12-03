const test = require('node:test');
const assert = require('node:assert/strict');
const {createHash} = require('node:crypto');

test('admin import manifest hashes the exact UTF-8 payloads, not itself', async () => {
  const {seal} = require('../../scripts/setup_builder/zip.js');
  const files = {'config/config.yaml': 'host: café\n', '.env': 'COMPOSE_PROFILES=history\n'};
  const archive = await seal(files, {release:'v1.2.3', version:3, schemaVersion:1, packageVersion:3});
  const m = JSON.parse(archive['manifest.json']);
  assert.deepEqual([m.format_version, m.target_release, m.builder_version, m.config_schema_version], [3,'v1.2.3',3,1]);
  assert.deepEqual(m.sha256, Object.fromEntries(Object.entries(files).map(([k,v]) => [k,createHash('sha256').update(v).digest('hex')])));
});

test('changing secret bytes does not change a single byte of the manifest', async () => {
  const {seal} = require('../../scripts/setup_builder/zip.js');
  const files = {'.env':'# public settings', 'secrets/admin_auth_password':'synthetic-one',
    'secrets/truenas_api_key':'synthetic-two', 'secrets/history_refresh_token':'synthetic-three'};
  const manifest = async payload => (await seal(payload, {}))['manifest.json'];
  const before = await manifest(files);
  for (const path of Object.keys(files).filter(name => name.startsWith('secrets/'))) {
    assert.ok(before === await manifest({...files, [path]:'replacement fixture of a different length'}),
      'secret bytes must not affect the manifest');
  }
  assert.deepEqual(Object.keys(JSON.parse(before).sha256), ['.env']);
});
