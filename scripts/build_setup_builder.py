"""Build one offline page. Deployment inputs come from the pinned release, never local settings."""
import argparse
import contextlib
import io
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / 'scripts/setup_builder'
# The post-publish wrap, unlike the tag itself, records the immutable registry index and commit.
TAG = 'v0.24.11'


def release_identity():
    wrap = (ROOT / 'docs' / f'RELEASE_WRAP_{TAG[1:]}.md').read_text(encoding='utf-8')
    rows = [line.split('|') for line in wrap.splitlines() if line.startswith('| GHCR publish verification |')]
    if len(rows) != 1 or [s.strip() for s in rows[0][1:3]] != ['GHCR publish verification', 'yes'] or rows[0][4].strip() != 'Pass':
        raise ValueError('No unique passing GHCR publication receipt for this release.')
    evidence = rows[0][3]
    images = set(re.findall(r'`(ghcr\.io/[a-z0-9./_-]+@sha256:[0-9a-f]{64})`', evidence))
    revisions = set(re.findall(r'`([0-9a-f]{40})`', evidence))
    named = set(re.findall(r'(?i)\brevision\s+`([0-9a-f]{40})`', evidence))
    if len(images) != 1 or len(revisions) != 1 or revisions != named:
        raise ValueError('The release receipt must name exactly one registry index and source commit.')
    return next(iter(images)), next(iter(revisions))


@contextlib.contextmanager
def release_tree():
    paths = ['app', 'history_service', 'docker-compose.yml', 'docker-compose.secrets.yml']
    raw = subprocess.check_output(['git', 'archive', '--format=zip', release_identity()[1], *paths], cwd=ROOT)
    with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(io.BytesIO(raw)) as archive:
        archive.extractall(tmp)
        yield Path(tmp)


def manifest(root):
    data = json.loads(subprocess.check_output([sys.executable, '-I', str(SRC / 'contract.py'), str(root)]))
    image = re.fullmatch(r'\$\{JBOD_UI_IMAGE:-([^{}]+):latest\}', data['compose']['services']['enclosure-ui']['image'])
    pinned, revision = release_identity()
    if image is None or pinned.partition('@')[0] != image[1]:
        raise ValueError('Review the released image reference before generating a package.')
    installer = {name: (SRC / source).read_text(encoding='utf-8') for name, source in
                 [('install.sh', 'install.sh'), ('setup/prepare.py', 'prepare.py'), ('setup/storage_trust.py', 'storage_trust.py')]}
    return dict(data, release=TAG, releaseRevision=revision, image=pinned, version=3, schemaVersion=1, packageVersion=3,
                installer=installer)


def render(data):
    import hashlib
    payload = json.dumps(data, sort_keys=True, separators=(',', ':')).replace('<', r'\u003c')
    sources = {k: (SRC / k).read_text(encoding='utf-8') for k in ['index.html', 'page.css', 'model.js', 'zip.js', 'page.js']}
    logo = (ROOT / 'docs/images/logo.svg').read_text(encoding='utf-8')
    values = {'STYLE': sources['page.css'], 'LOGO': logo, 'CONTRACT': payload, 'RELEASE': TAG,
              'DIGEST': data['image'].split('@sha256:')[1][:12],
              'SCRIPT': '\n'.join(sources[k] for k in ('model.js', 'zip.js', 'page.js'))}
    page = re.sub(r'@@([A-Z]+)@@', lambda m: values[m[1]], sources['index.html'])
    return '<!-- setup-builder sha256 of page below: ' + hashlib.sha256(page.encode()).hexdigest() + ' -->\n' + page


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--output', type=Path)
    group.add_argument('--manifest', action='store_true')
    group.add_argument('--test-release', action='store_true', help='Run the package matrix using the released loader and real Compose.')
    args = parser.parse_args()
    with release_tree() as root:
        data = manifest(root)
        if 'v' + data['appVersion'] != TAG:
            raise ValueError('Pinned image tag and release source version disagree.')
        if args.test_release:
            import os
            file = root / 'contract.json'
            file.write_text(json.dumps(data), encoding='utf-8')
            # The release is first on sys.path; only tests and builder sources come from this checkout.
            subprocess.run([sys.executable, '-I', '-c',
                'import sys,unittest;sys.path[:0]=sys.argv[1:3];unittest.main(module=None,argv=["test","tests.test_setup_builder"])',
                str(root), str(ROOT)], cwd=root, check=True,
                env={**os.environ, 'SETUP_BUILDER_MANIFEST': str(file), 'SETUP_BUILDER_COMPOSE': '1'})
        elif args.manifest:
            print(json.dumps(data, sort_keys=True))
        else:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_bytes(render(data).encode())


if __name__ == '__main__':
    main()
