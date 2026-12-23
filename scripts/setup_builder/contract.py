"""Export the schema and deployment definitions shared by release packages."""
import json
from pathlib import Path
import re
import sys

import yaml


def contract(root):
    sys.path.insert(0, str(root))
    from app import __version__
    from app.config import ENV_OVERRIDES, Settings
    from app.secret_files import MAX_SECRET_FILE_BYTES
    from app.services.profile_registry import _built_in_profiles, profile_is_system_layout
    from app.services.system_setup import default_ssh_commands_for_platform

    schema = Settings.model_json_schema()['$defs']
    truenas = schema['TrueNASConfig']['properties']
    ssh = schema['SSHConfig']['properties']
    compose = yaml.safe_load((root / 'docker-compose.yml').read_bytes())
    overlay = yaml.safe_load((root / 'docker-compose.secrets.yml').read_bytes())
    # The guided flows use the single-system loader's file references. BMC-only has none in this release.
    platforms = [p for p in truenas['platform']['enum'] if p in {'core', 'scale', 'linux', 'quantastor', 'esxi'}]
    defaults = {}
    for service in compose['services'].values():
        for entry in [*service.get('environment', {}).values(), *service.get('ports', [])]:
            for key, val in re.findall(r'\$\{([A-Z_]+):-([^{}]*)\}', str(entry)):
                defaults.setdefault(key, val)
    return {'compose': compose, 'secretOverlay': overlay, 'defaults': defaults, 'platforms': platforms,
            'pinsLeaf': 'tls_pin_leaf' in truenas,
            'appVersion': __version__, 'platformDefault': truenas['platform']['default'],
            'sshPort': ssh['port']['default'], 'sshKey': ssh['key_path']['default'],
            'fields': {k: list(v) for k, v in ENV_OVERRIDES.items() if v[0] in {'truenas', 'ssh'}},
            'secretBytes': MAX_SECRET_FILE_BYTES,
            'reserved': sorted({v.split(':')[0] for s in compose['services'].values() for v in s['volumes']
                                if v.startswith('./') and not v.startswith('./data:')} | {'./secrets'}),
            'sshCommands': {p: default_ssh_commands_for_platform(p) for p in platforms},
            'profiles': {p.id: p.label for p in _built_in_profiles() if profile_is_system_layout(p)}}


if __name__ == '__main__':
    print(json.dumps(contract(Path(sys.argv[1]))))
