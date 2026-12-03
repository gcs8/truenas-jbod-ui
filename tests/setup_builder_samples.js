// Generate all combinations with the same model and manifest as the browser.
const {defaults, build} = require('../scripts/setup_builder/model.js');
const manifest = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const {seal} = require('../scripts/setup_builder/zip.js');
async function samples() {
  const cases = [];
  for (const platform of manifest.platforms) {
    for (let mask = 0; mask < 8; mask++) {
      const opts = {...defaults(manifest), platform, host: 'array.example.test:9443', key: 'example value $!#',
        apiUser: 'reader', sshUser: 'reader', history: !!(mask & 1), admin: !!(mask & 2), backup: !!(mask & 4)};
      opts.access = mask & 1 ? 'lan' : 'local';
      opts.adminLan = mask === 7;
      opts.updates = mask & 4 ? 'latest' : 'release';
      opts.trust = ['first', 'system', 'file'][mask % 3];
      if (opts.access === 'lan' || opts.admin) Object.assign(opts, {basic:true,login:'reader',password:'example login'});
      if (mask === 7) Object.assign(opts, {ssh:true, uid:'10002', gid:'10003', data:'./state', origin:'https://ui.example.test'});
      if (mask === 7 && ['linux','esxi'].includes(platform)) opts.profile = Object.keys(manifest.profiles)[0];
      const {files} = build(manifest, opts, 'synthetic-refresh-token');
      cases.push({platform, mask, files:await seal(files,manifest)});
    }
  }
  process.stdout.write(JSON.stringify(cases));
}
samples().catch(err => { console.error(err.message); process.exitCode = 1; });
