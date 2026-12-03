const test = require('node:test');
const assert = require('node:assert/strict');
const {createHash} = require('node:crypto');

test('admin import manifest hashes the exact UTF-8 payloads, not itself', async () => {
  const {seal} = require('../../scripts/setup_builder/zip.js');
  const files = {'config/config.yaml': 'host: café\n', '.env': 'COMPOSE_PROFILES=history\n'};
  const archive = await seal(files, {release:'v1.2.3', version:2, schemaVersion:1, packageVersion:2});
  const m = JSON.parse(archive['manifest.json']);
  assert.deepEqual([m.format_version, m.target_release, m.builder_version, m.config_schema_version], [2,'v1.2.3',2,1]);
  assert.deepEqual(m.sha256, Object.fromEntries(Object.entries(files).map(([k,v]) => [k,createHash('sha256').update(v).digest('hex')])));
});
