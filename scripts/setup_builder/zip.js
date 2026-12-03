// Stored (uncompressed) ZIP32 entries: local headers, central directory, then EOCD.
// Filenames come from the generator, never from uploaded files. No external library.
const SetupArchive = (() => {
  const utf8 = new TextEncoder();
  function crc32(data) {
    let crc = -1;
    for (const byte of data) {
      crc ^= byte;
      for (let i = 0; i < 8; ++i) crc = (crc >>> 1) ^ ((crc & 1) ? 0xedb88320 : 0);
    }
    return (crc ^ -1) >>> 0;
  }
  function header(fields) {
    const bytes = [];
    for (const [size, value] of fields) {
      for (let i = 0; i < size; ++i) bytes.push((value >>> (8 * i)) & 255);
    }
    return Uint8Array.from(bytes);
  }
  function zip(files) {
    const entries = [], directory = [];
    let offset = 0;
    for (const [path, text] of Object.entries(files)) {
      const name = utf8.encode(path), data = utf8.encode(text);
      const common = [[2,20],[2,0x800],[2,0],[2,0],[2,33],[4,crc32(data)],
        [4,data.length],[4,data.length],[2,name.length],[2,0]];
      const local = header([[4,0x04034b50], ...common]);
      entries.push(local, name, data);
      directory.push(header([[4,0x02014b50],[2,0x0314], ...common, [2,0],[2,0],[2,0],
        [4,(path === 'install.sh' ? 0o100700 : 0o100600) << 16],[4,offset]]), name);
      offset += local.length + name.length + data.length;
    }
    const size = directory.reduce((n, part) => n + part.length, 0), count = directory.length / 2;
    const end = header([[4,0x06054b50],[2,0],[2,0],[2,count],[2,count],[4,size],[4,offset],[2,0]]);
    const bytes = new Uint8Array(offset + size + end.length);
    let pos = 0;
    for (const part of [...entries, ...directory, end]) { bytes.set(part, pos); pos += part.length; }
    return bytes;
  }
  async function seal(files, manifest) {
    const sha256 = {}, secretFiles = [];
    for (const [name, text] of Object.entries(files)) {
      if (name.startsWith('secrets/')) { secretFiles.push(name); continue; }
      const hash = new Uint8Array(await crypto.subtle.digest('SHA-256', utf8.encode(text)));
      sha256[name] = Array.from(hash, n => n.toString(16).padStart(2, '0')).join('');
    }
    const plan = files['setup/options.json'] ? JSON.parse(files['setup/options.json']) : {};
    return {...files, 'manifest.json': JSON.stringify({format_version:manifest.packageVersion, builder_version:manifest.version,
      target_release:manifest.release, release_digest:manifest.image?.split('@')[1], release_digest_short:manifest.image?.split('@sha256:')[1]?.slice(0,12),
      image:plan.image, image_digest:plan.image?.includes('@') ? plan.image.split('@')[1] : null, updates:plan.updates,
      network_access:plan.access, certificate_trust:plan.trust, config_schema_version:manifest.schemaVersion, secret_files:secretFiles.sort(), sha256}, null, 2) + '\n'};
  }
  return {zip, seal};
})();
if (typeof module !== 'undefined') module.exports = SetupArchive;
