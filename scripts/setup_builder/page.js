(() => {
  'use strict';
  const el = id => document.getElementById(id);
  const m = JSON.parse(el('contract').textContent), initial = SetupPackage.defaults(m);
  const labels = {core:'TrueNAS CORE', scale:'TrueNAS SCALE', quantastor:'QuantaStor', linux:'Linux (over SSH)', esxi:'VMware ESXi (over SSH)'};
  for (const p of m.platforms) el('platform').add(new Option(labels[p], p));
  el('profile').add(new Option('Detect the layout', ''));
  for (const [id, name] of Object.entries(m.profiles)) el('profile').add(new Option(name, id));
  if (!m.pinsLeaf) el('pinHelp').textContent = 'The selected release checks the exact certificate only during installation, not while the app runs.';
  const form = document.querySelector('form');
  for (const [key, value] of Object.entries(initial)) {
    if (el(key).type === 'radio') form.elements.namedItem(key).value = value;
    else if (typeof value === 'boolean') el(key).checked = value; else el(key).value = value;
  }
  // Inline explanations belong to their fields, including those revealed by the Advanced disclosure.
  for (const label of form.querySelectorAll('label')) {
    const control = label.control, help = label.nextElementSibling;
    if (control && control.type !== 'radio' && help?.tagName === 'P') {
      help.id ||= `${control.id}Help`; control.setAttribute('aria-describedby', help.id);
    }
  }
  const random = crypto.getRandomValues(new Uint8Array(32));
  const historyToken = Array.from(random, n => n.toString(16).padStart(2, '0')).join('');
  const read = () => Object.fromEntries(Object.entries(initial).map(([key, value]) =>
    [key, el(key).type === 'radio' ? form.elements.namedItem(key).value : typeof value === 'boolean' ? el(key).checked : el(key).value]));
  function sync() {
    const o = read(), only = SetupPackage.sshOnly(o.platform);
    el('apiUserRow').hidden = o.platform !== 'quantastor'; el('keyRow').hidden = only;
    el('keyLabel').textContent = o.platform === 'quantastor' ? "What's the API account password?" : "What's its API key?";
    el('sshRow').hidden = only; el('sshUserRow').hidden = !(only || o.ssh);
    el('firstHelp').hidden = o.trust !== 'first';
    el('trustRow').hidden = only; el('profileRow').hidden = !only; el('caRow').hidden = only || o.trust !== 'file';
    el('accessControls').hidden = !(o.access === 'lan' || o.admin || o.basic || el('advanced').open);
    el('adminLanRow').hidden = !(o.admin && o.access === 'lan');
    if (el('adminLanRow').hidden) el('adminLan').checked = false;
    el('accessWarning').hidden = o.access !== 'lan'; el('loginFields').hidden = !o.basic;
    el('updateHelp').textContent = o.updates === 'latest' ? 'Any pull can change the version without review.' : 'Staying on this release keeps the exact image shown above.';
    el('updates').setAttribute('aria-describedby','updateHelp');
    el('bind').value = o.access === 'lan' ? m.defaults.APP_BIND_ADDRESS : m.defaults.HISTORY_BIND_ADDRESS;
    el('preview').hidden = true; el('previews').replaceChildren();
  }
  function clearError() {
    for (const input of form.querySelectorAll('[aria-invalid]')) {
      input.removeAttribute('aria-invalid'); input.removeAttribute('aria-errormessage');
    }
    el('feedback').textContent = ''; el('inline-error')?.remove();
  }
  function showError(err) {
    const control = el(err.field);
    if (!control) { el('feedback').textContent = 'The package could not be created. Open this page in a current browser over HTTPS or from a saved file.'; return; }
    if (el('advanced').contains(control)) el('advanced').open = true;
    const msg = document.createElement('p'); msg.id = 'inline-error'; msg.className = 'error';
    msg.setAttribute('role', 'alert'); msg.textContent = err.message;
    (control.closest('label') || control).after(msg); control.setAttribute('aria-errormessage', msg.id);
    control.setAttribute('aria-invalid','true'); control.focus();
  }
  function section(name, text) {
    const d = document.createElement('details'), s = document.createElement('summary'), p = document.createElement('pre');
    s.textContent = name; p.textContent = text; d.append(s,p); return d;
  }
  function diff(before, after) {
    // Compare section/key paths rather than a line set: identical text in different services is a real change.
    const changes = [];
    function visit(a,b,path) {
      if (JSON.stringify(a) === JSON.stringify(b)) return;
      if (a && b && typeof a === 'object' && typeof b === 'object' && !Array.isArray(a) && !Array.isArray(b)) {
        for (const key of new Set([...Object.keys(a), ...Object.keys(b)])) visit(a[key],b[key],path ? `${path}.${key}` : key);
      } else {
        if (a !== undefined) changes.push(`- ${path}: ${JSON.stringify(a)}`);
        if (b !== undefined) changes.push(`+ ${path}: ${JSON.stringify(b)}`);
      }
    }
    visit(before,after,''); return changes.join('\n') || 'No changes from the UI-only settings.';
  }
  function showPreview(o, pack) {
    const base = SetupPackage.build(m, {...initial, platform:o.platform, host:o.host, apiUser:o.apiUser, sshUser:o.sshUser}, historyToken);
    const views = el('previews'); views.replaceChildren();
    const delta = section('Changes from a UI-only installation', diff(base.settings, pack.settings));
    delta.open = true; views.append(delta);
    for (const path of ['config/config.yaml','.env','docker-compose.yml','README.txt']) views.append(section(path, pack.files[path]));
    el('preview').hidden = false;
  }
  async function act(download) {
    clearError();
    try {
      const o = read(), pack = SetupPackage.build(m, o, historyToken);
      if (!download) { showPreview(o,pack); return; }
      el('download').disabled = true;
      const files = await SetupArchive.seal(pack.files, m);
      const url = URL.createObjectURL(new Blob([SetupArchive.zip(files)], {type:'application/zip'}));
      const link = document.createElement('a'); link.href = url; link.download = 'setup.zip';
      document.body.append(link); link.click(); link.remove(); setTimeout(() => URL.revokeObjectURL(url), 30000);
      function steps(id, items) {
        el(id).replaceChildren(...items.map(text => {
          const li = document.createElement('li');
          if (/^(?:umask|docker |sudo |mkdir |unzip |\.\/install\.sh$)/.test(text)) {
            const code = document.createElement('pre'); code.textContent = text; li.append(code);
          } else li.textContent = text;
          return li;
        }));
      }
      steps('instructions', pack.instructions); steps('handSteps', pack.manual); el('manual').open = false;
      el('setup').hidden = true; el('checklist').hidden = false; el('finished').focus();
    } catch (err) { showError(err); } finally { el('download').disabled = false; }
  }
  form.addEventListener('submit', e => { e.preventDefault(); act(true); });
  form.addEventListener('input', e => {
    if ((e.target === el('access') && el('access').value === 'lan') || (e.target === el('admin') && el('admin').checked)) el('basic').checked = true;
    if (e.target.name === 'trust' && e.target.value === 'file') el('advanced').open = true;
    clearError(); sync();
  });
  el('advanced').addEventListener('toggle', () => { el('accessControls').hidden = !(read().access === 'lan' || read().admin || read().basic || el('advanced').open); });
  el('platform').addEventListener('change', () => {
    // A credential given for one kind of box must not silently become another platform's password.
    for (const id of ['key','apiUser','sshUser','profile']) el(id).value = '';
    el('ssh').checked = false; sync();
  });
  el('download').addEventListener('click', () => act(true)); el('peek').addEventListener('click', () => act(false));
  el('back').addEventListener('click', () => { el('checklist').hidden = true; el('setup').hidden = false; el('platform').focus(); });
  sync();
})();
