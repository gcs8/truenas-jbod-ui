# Offline setup packages

The setup builder prepares a new Linux Docker installation. It does not deploy, import an existing install, change an appliance, or run discovery. CORE and SCALE use an API key, QuantaStor uses a user and password, and Linux and ESXi require a preconfigured read-only SSH account. The released loader cannot take a BMC-only system password by reference, so use System Setup for that platform. Proxmox is not in the targeted release. The lifecycle qualification and independent walkthrough in #463 remain separate from the generated-config checks.

## Package format 1

`setup.zip` is a stored ZIP32 archive of UTF-8 files with Unix mode 0600. Extract into a new private directory. Stable required names:

- `docker-compose.yml`: the selected services from the pinned release, with a fixed release image and only the secret mounts each selected service needs.
- `.env`: `COMPOSE_PROFILES`, addresses, ports and ownership settings. A comment explains the component list; the assignment itself is active. An empty list means UI only. Use the builder again for a different new installation, not to overwrite existing files.
- `config/config.yaml`: settings for the release loader. The API paths use the implicit single system, since per-system credential references are not available in this release. SSH-only systems can select a built-in chassis profile. API-based systems start with the automatic layout.
- `README.txt`: the selected installation commands, prerequisites and checks.
- `manifest.json`: `format_version`, `builder_version`, `target_release`, `config_schema_version` and `sha256` (a map from every other file's relative name to its lowercase SHA-256 digest over exact uncompressed bytes). Hashing the manifest itself would be circular. Schema version 1 identifies this builder's supported config format; the target release identifies the app loader. Hashes detect changes, not authorship.

Optional `secrets/` files correspond to chosen inputs and the release's secrets overlay. Blank appliance credentials are not packaged; the checklist prompts for them locally. History gets a browser-generated token shared only by the UI and history service. A self-supplied CA, SSH identity and verified host key, and a backup passphrase are provisioned on the host, not uploaded. Treat the whole archive as private, including hashes of secret files. The backup scheduler archives settings on changes, not appliance credentials or history. No admin import is implemented here.

## Build and publish

Run `python scripts/build_setup_builder.py --output setup/index.html` in a full clone with the app's Python requirements installed. Open that single HTML file directly, or serve it over HTTPS. Rendering and ZIP creation use no remote resources or third-party JavaScript. The ZIP writer is project code; no Immich code or assets are used.

The builder has two source identities: the checkout supplies its template, code and project logo; the pinned stable release commit supplies the Pydantic schema, SSH presets, built-in profiles, Compose services and secrets overlay. `--manifest` prints the generated browser contract. To retarget a release, update the stable pin, review the platform and profile set, and run `python scripts/build_setup_builder.py --test-release`. It parses every generated sample with Docker Compose and loads it with the targeted app code, without starting containers.

The Pages workflow builds `setup/index.html` into a separate staging directory. It browser-tests those bytes and checks their digest after a manual publication. It copies the checked-in demo unchanged; its in-page setup link arrives with the next stable demo rebuild. No generated builder, screenshot or operator package is checked in. README and Wiki link tests use the staged page before publication, not a potentially older release on Pages.
