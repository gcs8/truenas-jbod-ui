const {test, expect} = require('@playwright/test');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {pathToFileURL} = require('node:url');
const {execFileSync} = require('node:child_process');
const root = path.resolve(__dirname, '..');
let temporary, file;
test.beforeAll(() => {
  temporary = fs.mkdtempSync(path.join(os.tmpdir(), 'setup-browser-'));
  file = process.env.SETUP_BUILDER_ARTIFACT || path.join(temporary, 'index.html');
  if (!process.env.SETUP_BUILDER_ARTIFACT) execFileSync(process.env.PYTHON || 'python3',
    ['scripts/build_setup_builder.py', '--output', file], {cwd:root});
});
test.afterAll(() => fs.rmSync(temporary, {recursive:true, force:true}));
for (const [width, advanced] of [[390, false], [390, true], [1920, false], [1920, true]]) {
  const route = advanced ? 'advanced' : 'minimal';
  test(`offline ${route} setup at ${width}px`, async ({page, context}) => {
    await page.setViewportSize({width, height:900});
    const requests = [], errors = [];
    page.on('pageerror', e => errors.push(e.message));
    const capture = async name => {
      const directory = process.env.SETUP_BUILDER_CAPTURES;
      if (!directory) return;
      fs.mkdirSync(directory, {recursive:true});
      await page.screenshot({path:path.join(directory, `${width}-${route}-${name}.png`), fullPage:true});
    };
    const url = pathToFileURL(file).href;
    context.on('request', r => { if (r.url() !== url) requests.push(r.url()); });
    await context.setOffline(true);
    await page.goto(url);
    await expect(page.getByRole('radio', {name:'Trust the certificate it shows the first time (recommended)', exact:true})).toBeChecked();
    await capture('connection');
    await expect(page.getByLabel('Docker host bind address')).not.toBeVisible();
    await page.getByRole('button', {name:'Download setup.zip'}).click();
    await expect(page.locator('#host')).toBeFocused();
    await capture('validation');
    await expect(page.locator('#host')).toHaveAttribute('aria-invalid','true');
    await page.getByLabel('What kind of storage box is this?').selectOption(advanced ? 'quantastor' : 'scale');
    await page.locator('#host').fill('nas.example.test');
    if (advanced) await page.locator('#apiUser').fill('reader');
    await page.locator('#key').fill('sample credential');
    if (advanced) {
      await page.locator('#history').check();
      await page.getByText('Advanced settings', {exact:true}).focus();
      await page.keyboard.press('Enter');
      await page.locator('#admin').check(); await page.locator('#backup').check();
      await page.locator('#ssh').check(); await page.locator('#sshUser').fill('reader');
      await page.getByRole('radio', {name:'I have my own certificate authority file (advanced)'}).check();
      await page.locator('#access').selectOption('lan');
      await expect(page.locator('#basic')).toBeChecked();
      await expect(page.locator('#adminLan')).not.toBeChecked();
      await expect(page.locator('#adminLanHelp')).toContainText('unencrypted');
      if (width === 1920) await page.locator('#adminLan').check();
      await page.locator('#password').fill('synthetic example');
      await page.getByRole('radio', {name:'Always follow the newest release'}).check();
      for (const label of await page.locator('.radio-choice span').all()) {
        expect(await label.evaluate(n => n.scrollWidth <= n.clientWidth + 1)).toBe(true);
      }
      await expect(page.locator('#updateHelp')).toContainText('without review');
      await capture('advanced');
      await page.getByRole('button', {name:'Preview files'}).click();
      await expect(page.locator('#preview')).toContainText('backup-scheduler');
      await expect(page.locator('#preview')).not.toContainText('sample credential');
      await capture('preview');
    }
    const downloaded = page.waitForEvent('download');
    await page.getByRole('button', {name:'Download setup.zip'}).click();
    const download = await downloaded;
    expect(download.suggestedFilename()).toBe('setup.zip');
    await capture('checklist');
    const zip = path.join(temporary, width + '.zip'); await download.saveAs(zip);
    await expect(page.getByRole('heading', {name:'Start your enclosure UI'})).toBeFocused();
    await expect(page.locator('#instructions li')).toHaveCount(advanced ? 6 : 4);
    await expect(page.locator('#instructions')).toContainText('./install.sh');
    await expect(page.locator('#instructions')).not.toContainText('sudo');
    await expect(page.locator('#handSteps')).not.toBeVisible();
    await page.locator('#manual summary').click();
    await expect(page.locator('#handSteps')).toContainText('docker compose pull && docker compose up -d');
    if (!advanced) await expect(page.locator('#handSteps')).toContainText('installation/.accepted-storage.pem');
    if (advanced && width === 390) await expect(page.locator('#handSteps')).toContainText('ssh -N -L 8082:127.0.0.1:8082');
    execFileSync(process.env.PYTHON || 'python3', ['-c', `
import json, zipfile, hashlib, sys
with zipfile.ZipFile(sys.argv[1]) as z:
    assert z.testzip() is None
    m = json.loads(z.read('manifest.json'))
    advanced = sys.argv[3].endswith('password')
    assert m['network_access'] == ('lan' if advanced else 'local')
    assert m['certificate_trust'] == ('file' if advanced else 'first')
    assert m['updates'] == ('latest' if advanced else 'release')
    assert m['release_digest'].startswith('sha256:' + m['release_digest_short'])
    assert (m['image'].endswith(':latest') if advanced else m['image'].endswith('@' + m['release_digest']))
    assert m['format_version'] == 3
    secrets = {n for n in z.namelist() if n.startswith('secrets/')}
    assert set(m['secret_files']) == secrets and set(m['sha256']).isdisjoint(secrets)
    assert set(z.namelist()) == set(m['sha256']) | secrets | {'manifest.json'}
    assert ('ADMIN_BIND_ADDRESS=' + ('0.0.0.0' if advanced and sys.argv[4] == '1920' else '127.0.0.1')) in z.read('.env').decode().splitlines()
    assert all(hashlib.sha256(z.read(k)).hexdigest() == v for k,v in m['sha256'].items())
    assert {'.env', 'docker-compose.yml', 'config/config.yaml', 'README.txt', 'install.sh', 'setup/prepare.py'} <= set(m['sha256'])
    assert z.getinfo('install.sh').external_attr >> 16 == 0o100700
    assert '--profile' not in z.read('README.txt').decode()
    assert sys.argv[2] in z.read('.env').decode().splitlines()
    assert b'sample credential' == z.read(sys.argv[3])
`, zip, 'COMPOSE_PROFILES=' + (advanced ? 'history,admin,backup-scheduler' : ''),
      'secrets/truenas_api_' + (advanced ? 'password' : 'key'), String(width)]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
    expect(requests).toEqual([]); expect(errors).toEqual([]);
  });
}
