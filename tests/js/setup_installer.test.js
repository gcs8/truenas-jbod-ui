const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {spawnSync, execFileSync} = require('node:child_process');
const {seal, zip} = require('../../scripts/setup_builder/zip.js');
const {defaults, build} = require('../../scripts/setup_builder/model.js');
const root = path.resolve(__dirname, '../..');

// This Linux integration uses actual unzip and ShellCheck in the release-matrix CI step.
// The ordinary JS unit job needs neither Python runtime dependencies nor a Docker daemon.
test('install the downloaded package on a scratch host', {skip: !process.env.SETUP_INSTALLER_MANIFEST}, async t => {
  const m = JSON.parse(fs.readFileSync(process.env.SETUP_INSTALLER_MANIFEST, 'utf8'));
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'jbod-installer-'));
  t.after(() => fs.rmSync(tmp, {recursive:true, force:true}));
  const pkg = path.join(tmp, 'package'), bin = path.join(tmp, 'bin'), log = path.join(tmp, 'calls');
  fs.mkdirSync(pkg,{mode:0o700}); fs.mkdirSync(bin); fs.writeFileSync(log,'');
  const opts = {...defaults(m), host:'nas.example.test', trust:'system', key:'synthetic-fixture-only', admin:true, basic:true, password:'synthetic-login'};
  const {files,instructions} = build(m, opts, 'test-only');
  assert.ok(files['install.sh'], 'the ZIP must ship its installer');
  assert.equal(instructions.length,4); assert.equal(instructions[2],'./install.sh');
  assert.deepEqual(instructions.filter(x => /umask|sudo|--quiet|ssh -N/.test(x)), []);
  const archive = await seal(files,m);
  fs.writeFileSync(path.join(tmp,'setup.zip'), zip(archive));
  execFileSync('unzip',['-q','../setup.zip'],{cwd:pkg});
  assert.equal(fs.statSync(path.join(pkg,'install.sh')).mode & 0o777,0o700);
  execFileSync('shellcheck',[path.join(pkg,'install.sh')]);
  fs.writeFileSync(path.join(bin,'docker'), `#!/bin/bash\nprintf '%s\\n' "$*" >> '${log}'\n[[ ! -f '${tmp}/stop' || "$*" != *'pull' ]]\n`,{mode:0o700});
  const run = (...args) => spawnSync('./install.sh', args, {cwd:pkg,encoding:'utf8', timeout:10000,
    env:{HOME:tmp,PATH:bin+':/usr/bin:/bin',COMPOSE_FILE:'irrelevant.yml', COMPOSE_PROFILES:'admin', DOCKER_HOST:'tcp://unused.invalid'}});
  const unknown = path.join(pkg,'installation'); fs.mkdirSync(unknown,{mode:0o700}); fs.writeFileSync(path.join(unknown,'keep'),'unrelated');
  assert.notEqual(run('--force').status,0); assert.equal(fs.readFileSync(path.join(unknown,'keep'),'utf8'),'unrelated');
  assert.equal(fs.readFileSync(log,'utf8'),''); fs.rmSync(unknown,{recursive:true});
  fs.writeFileSync(path.join(pkg,'secrets/truenas_api_key'),'synthetic replacement');
  const first = run(); assert.equal(first.status,0,first.stderr); assert.match(first.stdout,/http:\/\/127\.0\.0\.1:8080/);
  assert.match(first.stdout, /ssh -N -L 8082:127\.0\.0\.1:8082 USER@DOCKER-HOST/);
  assert.match(files['README.txt'], /ssh -N -L 8082:127\.0\.0\.1:8082/);
  const calls = () => fs.readFileSync(log,'utf8').trim().split('\n');
  assert.match(calls().join('\n'),/config --quiet\n[^\n]*pull\n[^\n]*up -d --wait --wait-timeout \d+/);
  assert.ok(calls().every(line => line.includes('-f docker-compose.yml') && !line.includes('irrelevant.yml')));
  const runtime=path.join(pkg,'installation'), config=path.join(runtime,'config/config.yaml');
  assert.equal(fs.statSync(runtime).mode & 0o777,0o700);
  assert.equal(fs.readFileSync(config,'utf8'),files['config/config.yaml']);
  assert.equal(fs.readFileSync(path.join(runtime,'secrets/truenas_api_key'),'utf8'),'synthetic replacement');
  assert.equal(run().status,0); // no duplicate prompts or file replacement
  const saved = 'systems:\n  - id: added\n    truenas:\n      host: https://second.example.test\n      api_key: synthetic\n';
  fs.writeFileSync(config,saved);
  const key = path.join(runtime,'secrets/truenas_api_key');
  fs.writeFileSync(key,'rotated fixture');
  const dotenv = path.join(runtime,'.env');
  const updated = files['.env'].replace(/^JBOD_UI_IMAGE=.*$/m,'JBOD_UI_IMAGE=example.test/ui:v2')
    .replace('ADMIN_AUTO_STOP_SECONDS=0','ADMIN_AUTO_STOP_SECONDS=3600')
    .concat('COMPOSE_PROFILES="history" # last one wins\nJBOD_UI_IMAGE=\'example.test/ui:v3\'  \nAPP_PORT=8090\n')
    .replaceAll('\n','\r\n');
  fs.writeFileSync(dotenv,updated);
  for (const args of [[],['--force']]) {
    const rerun = run(...args);
    assert.equal(rerun.status,0,rerun.stderr);
    assert.doesNotMatch(rerun.stdout,/8082/);
    assert.match(rerun.stdout,/http:\/\/127\.0\.0\.1:8090/);
    assert.equal(fs.readFileSync(config,'utf8'),saved);
    assert.equal(fs.readFileSync(key,'utf8'),'rotated fixture');
    assert.equal(fs.readFileSync(dotenv,'utf8'),updated);
  }
  fs.appendFileSync(dotenv, 'APP_PUBLIC_ORIGIN=https://ui.example.test\n');
  assert.match(run().stdout,/Open https:\/\/ui\.example\.test /);
  fs.writeFileSync(path.join(tmp,'stop'),''); fs.writeFileSync(log,'');
  const failed=run(); assert.notEqual(failed.status,0); assert.match(failed.stderr,/pull|download/i);
  assert.ok(!calls().some(l=>l.includes('up -d'))); assert.ok(!failed.stdout.includes('Open http'));
  fs.unlinkSync(path.join(tmp,'stop')); fs.writeFileSync(log,'');
  fs.appendFileSync(dotenv, Buffer.from([35,255,10]));
  assert.match(run().stderr,/\.env.*UTF-8/); assert.equal(fs.readFileSync(log,'utf8'),'');
  fs.writeFileSync(dotenv,updated + 'COMPOSE_FILE=other.yml\n');
  assert.notEqual(run().status,0); assert.equal(fs.readFileSync(log,'utf8'),'');
  const rejected = fs.readFileSync(dotenv);
  assert.notEqual(run('--force').status,0); assert.deepEqual(fs.readFileSync(dotenv),rejected);
  fs.writeFileSync(dotenv,updated);
  fs.unlinkSync(config); fs.symlinkSync(key,config);
  assert.notEqual(run('--force').status,0); assert.equal(fs.readFileSync(log,'utf8'),'');
  fs.unlinkSync(config); fs.writeFileSync(config,saved);
  fs.appendFileSync(path.join(pkg,'.env'),'# edited\n');
  assert.notEqual(run('--force').status,0); assert.equal(fs.readFileSync(log,'utf8'),'');
});

test('adding Admin later tells local users when it has no password',
  {skip: !process.env.SETUP_INSTALLER_MANIFEST}, async t => {
    const m = JSON.parse(fs.readFileSync(process.env.SETUP_INSTALLER_MANIFEST));
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(),'jbod-admin-'));
    t.after(() => fs.rmSync(tmp,{recursive:true,force:true}));
    const opts = {...defaults(m),host:'nas.example.test',trust:'system',key:'fixture'};
    fs.writeFileSync(path.join(tmp,'setup.zip'),zip(await seal(build(m,opts,'fixture').files,m)));
    execFileSync('unzip',['-q','setup.zip'],{cwd:tmp});
    fs.writeFileSync(path.join(tmp,'docker'),'#!/bin/sh\nexit 0\n',{mode:0o700});
    const run = () => execFileSync('./install.sh',[],{cwd:tmp,env:{HOME:path.join(tmp,'home'),PATH:tmp+':/usr/bin:/bin'},encoding:'utf8'});
    assert.doesNotMatch(run(),/8082/);
    fs.appendFileSync(path.join(tmp,'installation/.env'), 'COMPOSE_PROFILES="history,admin" # added\r\n');
    for (const text of [run(),fs.readFileSync(path.join(tmp,'README.txt'),'utf8')]) {
      assert.match(text,/127\.0\.0\.1:8082/); assert.match(text,/no password/); assert.match(text,/ADMIN_AUTH_PASSWORD/);
    }
    fs.appendFileSync(path.join(tmp,'installation/.env'), 'export\tADMIN_PORT=9092\n');
    assert.match(run(),/127\.0\.0\.1:9092/);
    fs.appendFileSync(path.join(tmp,'installation/.env'), 'export\tADMIN_BIND_ADDRESS=0.0.0.0\n');
    assert.throws(run,/ADMIN_BIND_ADDRESS/);
  });

test('an SSH key owned by a different user stops setup before Docker',
  {skip: !process.env.SETUP_INSTALLER_MANIFEST}, async t => {
    const m = JSON.parse(fs.readFileSync(process.env.SETUP_INSTALLER_MANIFEST));
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(),'jbod-owner-'));
    t.after(() => fs.rmSync(tmp,{recursive:true,force:true}));
    const opts = {...defaults(m),platform:'linux',host:'nas.example.test',sshUser:'reader',uid:String(process.getuid()+1)};
    fs.writeFileSync(path.join(tmp,'setup.zip'),zip(await seal(build(m,opts,'fixture').files,m)));
    execFileSync('unzip',['-q','setup.zip'],{cwd:tmp});
    for (const name of ['id_truenas','known_hosts']) fs.writeFileSync(path.join(tmp,'config/ssh',name),'fixture',{mode:0o600});
    fs.writeFileSync(path.join(tmp,'docker'),'#!/bin/sh\ntouch "${0%/*}/called"\n',{mode:0o700});
    const result = spawnSync('./install.sh',[],{cwd:tmp,env:{HOME:path.join(tmp,'home'),PATH:tmp+':/usr/bin:/bin'},encoding:'utf8'});
    assert.notEqual(result.status,0); assert.match(result.stderr,/APP_UID.*APP_GID/);
    assert.ok(!fs.existsSync(path.join(tmp,'called')));
  });

test('advanced package asks only for missing human inputs and keeps the recovery key on replay',
  {skip: !process.env.SETUP_INSTALLER_MANIFEST}, async t => {
    const m = JSON.parse(fs.readFileSync(process.env.SETUP_INSTALLER_MANIFEST, 'utf8'));
    const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'jbod-backup-test-'));
    const pkg = path.join(tmp,'package'), bin = path.join(tmp,'bin');
    fs.mkdirSync(pkg,{mode:0o700}); fs.mkdirSync(bin);
    const realOwnership = process.env.SETUP_INSTALLER_VERIFY_OWNERSHIP === '1';
    if (realOwnership) assert.equal(process.env.SETUP_INSTALLER_TEST_HOST,'github-hosted','native ownership test is hosted-runner only');
    t.after(() => {
      // On a disposable hosted runner only, return our fixed fixture directories for teardown.
      if (realOwnership) for (const name of ['config/backup-secrets','backups','backup-api','backup-journal','backup-status']) {
        const target = path.join(pkg,'installation',name);
        if (fs.existsSync(target)) execFileSync('/usr/bin/sudo',['-n','/usr/bin/chown','--no-dereference',String(process.getuid()),target]);
      }
      fs.rmSync(tmp,{recursive:true,force:true});
    });
    fs.writeFileSync(path.join(bin,'docker'), `#!/bin/bash\nprintf '%s\\n' "$*" >> '${tmp}/calls'\n`,{mode:0o700});
    fs.writeFileSync(path.join(bin,'ip'), `#!/bin/sh\nprintf '%s\\n' '[{"prefsrc":"192.0.2.25"}]'\n`, {mode:0o700});
    if (!realOwnership) fs.writeFileSync(path.join(bin,'sudo'), `#!/usr/bin/python3\nimport os,stat,sys\nassert sys.argv[1:6]==['--','/usr/bin/python3','-I','-S','-c']\nassert os.stat('.').st_ino == int(sys.argv[-1])\nopen('group-used','w').write(sys.argv[-3])\n`,{mode:0o700});
    const opts = {...defaults(m), uid:String(process.getuid()), gid:String(process.getgid()), host:'nas.example.test', key:'synthetic-only', ssh:true, sshUser:'reader', trust:'file', backup:true, access:'lan', basic:true, login:'reader', password:'synthetic-only'};
    const {files, instructions} = build(m, opts, 'synthetic-token'); assert.equal(instructions.length,6);
    fs.writeFileSync(path.join(tmp,'setup.zip'),zip(await seal(files,m)));
    execFileSync('unzip',['-q','../setup.zip'],{cwd:pkg});
    const env = {HOME:realOwnership ? process.env.HOME : tmp,PATH:bin+':/usr/bin:/bin'};
    const pre = spawnSync('./install.sh',[],{cwd:pkg,env,encoding:'utf8'});
    assert.notEqual(pre.status,0); assert.match(pre.stderr,/config\/storage-ca.pem/); assert.ok(!fs.existsSync(path.join(tmp,'calls')));
    for (const name of ['config/ssh/id_truenas','config/ssh/known_hosts','config/storage-ca.pem'])
      fs.writeFileSync(path.join(pkg,name), 'synthetic file\n',{mode:0o600});
    const tty = path.join(root,'tests/setup_installer_terminal.py');
    execFileSync('/usr/bin/python3',['-I',tty,'2'],{cwd:pkg,env,timeout:30000});
    execFileSync('/usr/bin/python3',['-I',tty,'0'],{cwd:pkg,env,timeout:30000});
    const runtime=path.join(pkg,'installation');
    const key = fs.statSync(path.join(runtime,'config/ssh/id_truenas'));
    assert.deepEqual([key.uid,key.gid,key.mode & 0o777],[process.getuid(),process.getgid(),0o600]);
    const keyPath = path.join(runtime,'config/ssh/id_truenas');
    const retry = () => spawnSync('./install.sh',['--force'],{cwd:pkg,env,encoding:'utf8'});
    fs.chmodSync(keyPath,0o640);
    const shared = retry(); assert.equal(shared.status,0,shared.stderr); assert.doesNotMatch(shared.stderr,/APP_GID/);
    fs.chmodSync(keyPath,0o600);
    fs.appendFileSync(path.join(runtime,'.env'),`APP_GID=${process.getgid()+1}\n`);
    const privateKey = retry(); assert.equal(privateKey.status,0,privateKey.stderr); assert.doesNotMatch(privateKey.stderr,/APP_GID/);
    if (!realOwnership) assert.equal(Number(fs.readFileSync(path.join(runtime,'group-used'))),process.getgid()+1);
    fs.appendFileSync(path.join(runtime,'.env'),`APP_UID=${process.getuid()+1}\n`);
    const mismatch = retry(); assert.equal(mismatch.status,0,mismatch.stderr); assert.match(mismatch.stderr,/APP_UID/);
    assert.match(fs.readFileSync(path.join(runtime,'.env'),'utf8'), /^APP_PUBLIC_ORIGIN=http:\/\/192\.0\.2\.25:8080$/m);
    assert.match(fs.readFileSync(path.join(runtime,'config/config.yaml'),'utf8'), /public_origin: "http:\/\/192\.0\.2\.25:8080"/);
    if (realOwnership) {
      for (const [name,mode,gid] of [['backups',0o700,0],['config/backup-secrets',0o700,0],
        ['backup-status',0o2750,process.getgid()+1],['backup-api',0o2770,process.getgid()+1],['backup-journal',0o2770,process.getgid()+1]]) {
        const s=fs.statSync(path.join(runtime,name)); assert.deepEqual([s.uid,s.gid,s.mode & 0o7777],[0,gid,mode]);
      }
      const metadata=execFileSync('/usr/bin/sudo',['-n','/usr/bin/stat','-c','%u:%g:%a',
        path.join(runtime,'config/backup-secrets/archive-passphrase')],{encoding:'utf8'}).trim();
      assert.equal(metadata,'0:0:600');
    } else assert.equal(fs.readFileSync(path.join(runtime,'config/backup-secrets/archive-passphrase'),'utf8'),'synthetic recovery phrase');
  });

test('installer explains its Linux and flock prerequisites before opening a lock', {skip:process.platform !== 'linux'}, t => {
  const bin = fs.mkdtempSync(path.join(os.tmpdir(), 'jbod-prereq-'));
  t.after(() => fs.rmSync(bin, {recursive:true, force:true}));
  for (const [system, reason] of [['Darwin', 'This installer runs on a Linux Docker host'], ['Linux', 'flock is missing, install util-linux']]) {
    fs.writeFileSync(path.join(bin,'uname'), `#!/bin/sh\nprintf '%s\\n' '${system}'\n`, {mode:0o700});
    const result = spawnSync('/bin/bash',[path.join(root,'scripts/setup_builder/install.sh')],
      {cwd:bin,encoding:'utf8',env:{HOME:bin,PATH:bin}});
    assert.notEqual(result.status,0); assert.ok(result.stderr.includes(reason),result.stderr);
    assert.doesNotMatch(result.stderr,/Another installer/);
  }
});

test('documented unpack command creates a 0700 folder under umask 0002 inside a non-0700 home',
  {skip: !process.env.SETUP_INSTALLER_MANIFEST || process.platform !== 'linux'}, async t => {
    const m = JSON.parse(fs.readFileSync(process.env.SETUP_INSTALLER_MANIFEST, 'utf8'));
    const uid = process.getuid();
    const hasPrivateAncestor = dir => {
      let cur = fs.realpathSync(dir);
      while (true) {
        const st = fs.lstatSync(cur);
        if (st.uid === uid && (st.mode & 0o777) === 0o700) return true;
        const parent = path.dirname(cur);
        if (parent === cur) return false;
        cur = parent;
      }
    };
    const baseTmp = hasPrivateAncestor(os.tmpdir()) && fs.existsSync('/tmp') ? '/tmp' : os.tmpdir();
    const tmp = fs.mkdtempSync(path.join(baseTmp, 'jbod-unpack-'));
    t.after(() => fs.rmSync(tmp, {recursive: true, force: true}));
    fs.chmodSync(tmp, 0o755);
    const home = path.join(tmp, 'home');
    const bin = path.join(tmp, 'bin');
    const log = path.join(tmp, 'calls');
    fs.mkdirSync(home, {mode: 0o750});
    fs.chmodSync(home, 0o750);
    fs.mkdirSync(bin);
    fs.writeFileSync(log, '');
    assert.equal(fs.statSync(tmp).mode & 0o777, 0o755);
    assert.equal(fs.statSync(home).mode & 0o777, 0o750);

    const opts = {...defaults(m), host: 'nas.example.test', trust: 'system', key: 'synthetic-fixture-only'};
    const {files, instructions} = build(m, opts, 'test-only');
    const archive = await seal(files, m);
    fs.writeFileSync(path.join(home, 'setup.zip'), zip(archive), {mode: 0o600});
    fs.writeFileSync(path.join(bin, 'docker'), `#!/bin/bash\nprintf '%s\\n' "$*" >> '${log}'\n`, {mode: 0o700});

    const env = {HOME: home, PATH: bin + ':/usr/bin:/bin'};
    const ok = spawnSync('/bin/bash', ['--norc', '--noprofile', '-euo', 'pipefail', '-c', `umask 0002 && ${instructions[1]} && ./install.sh`], {
      cwd: home, encoding: 'utf8', timeout: 10000, env,
    });
    assert.equal(ok.status, 0, ok.stderr);
    assert.match(ok.stdout, /http:\/\/127\.0\.0\.1:8080/);
    assert.equal(instructions[1], 'mkdir -m 700 jbod-install && unzip setup.zip -d jbod-install && cd jbod-install');
    assert.ok(files['README.txt'].includes(instructions[1]), 'README.txt must include the private unpack command');
    const unpacked = path.join(home, 'jbod-install');
    assert.equal(fs.statSync(unpacked).mode & 0o777, 0o700);
    assert.equal(fs.statSync(path.join(unpacked, 'installation')).mode & 0o777, 0o700);

    // Bare unzip under umask 0002 creates a group-writable 0775 folder that validate_root() must still reject.
    const unsafeDir = path.join(home, 'unsafe-install');
    const unpackUnsafe = spawnSync('/bin/bash', ['--norc', '--noprofile', '-euo', 'pipefail', '-c', 'umask 0002 && unzip -q setup.zip -d unsafe-install'], {
      cwd: home, encoding: 'utf8', timeout: 10000, env: {HOME: home, PATH: '/usr/bin:/bin'},
    });
    assert.equal(unpackUnsafe.status, 0, unpackUnsafe.stderr);
    assert.equal(fs.statSync(unsafeDir).mode & 0o777, 0o775);
    fs.writeFileSync(log, '');
    const rejected = spawnSync('./install.sh', [], {
      cwd: unsafeDir, encoding: 'utf8', timeout: 10000, env,
    });
    assert.notEqual(rejected.status, 0);
    assert.match(rejected.stderr, /Unpack setup\.zip into a new private folder/);
    assert.equal(fs.readFileSync(log, 'utf8'), '');
  });
