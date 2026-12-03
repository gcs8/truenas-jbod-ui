# Offline setup packages

The setup builder prepares a new Linux Docker installation. It does not deploy, import an existing install, change an appliance, or run discovery. CORE and SCALE use an API key, QuantaStor uses a user and password, and Linux and ESXi require a preconfigured read-only SSH account. The released loader cannot take a BMC-only system password by reference, so use System Setup for that platform. Proxmox is not in the targeted release. The lifecycle qualification and independent walkthrough in #463 remain separate from the generated-config checks.

## Package format 2

`setup.zip` is a stored ZIP32 archive of UTF-8 files with Unix mode 0600 except for `install.sh` (0700). Extract into a new private directory. Stable required names:

- `docker-compose.yml`: the selected services from the pinned release, with a fixed release image and only the secret mounts each selected service needs.
- `.env`: `COMPOSE_PROFILES`, addresses, ports and ownership settings. A comment explains the component list; the assignment itself is active. An empty list means UI only. Use the builder again for a different new installation, not to overwrite existing files.
- `config/config.yaml`: settings for the release loader. The API paths use the implicit single system, since per-system credential references are not available in this release. SSH-only systems can select a built-in chassis profile. API-based systems start with the automatic layout.
- `install.sh`: the Linux installer. Run it as your Docker user, not as root. It needs Bash, Python 3, `flock`, a local Docker Engine and Compose with `up --wait` support.
- `setup/prepare.py` and `setup/options.json`: host file preparation and the choices it needs. The installer checks the manifest hashes before copying inputs into `installation/`, a new private directory beneath the extracted package. It pins the Compose file, project, environment file and local Docker socket. It prints the URL only after the selected containers report ready. This does not test the appliance connection.
- `README.txt`: four basic steps and any CA/SSH files you need to supply. The manual commands, remote-host tip and troubleshooting follow those steps.

Rerun `./install.sh` from the same extracted package after a failure. It keeps saved credentials, backup passphrases and runtime data; it refuses to overwrite a changed managed file unless you pass `--force`. Even then, it will not adopt another package or an existing, unmarked installation. For encrypted settings backups it asks for a passphrase without echoing it. Only preparation of backup ownership and modes uses `sudo`, not Docker or the whole installer. Use a private folder and a package you built yourself. A manifest is not a signature for executable code.

- `manifest.json`: `format_version`, `builder_version`, `target_release`, `config_schema_version` and `sha256` (a map from every other file's relative name to its lowercase SHA-256 digest over exact uncompressed bytes). Hashing the manifest itself would be circular. Schema version 1 identifies this builder's supported config format; the target release identifies the app loader. Hashes detect changes, not authorship.

Optional `secrets/` files correspond to chosen inputs and the release's secrets overlay. Blank appliance credentials are not packaged; the installer prompts for them locally. History gets a browser-generated token shared only by the UI and history service. A self-supplied CA, SSH identity and verified host key, and a backup passphrase are provisioned on the host, not uploaded. Treat the whole archive as private, including hashes of secret files. The backup scheduler archives settings on changes, not appliance credentials or history. No admin import is implemented here.

## Build and publish

Run `python scripts/build_setup_builder.py --output setup/index.html` in a full clone with the app's Python requirements installed. Open that single HTML file directly, or serve it over HTTPS. Rendering and ZIP creation use no remote resources or third-party JavaScript. The ZIP writer is project code; no Immich code or assets are used.

The builder has two source identities: the checkout supplies its template, code and project logo; the pinned stable release commit supplies the Pydantic schema, SSH presets, built-in profiles, Compose services and secrets overlay. `--manifest` prints the generated browser contract. To retarget a release, update the stable pin, review the platform and profile set, and run `python scripts/build_setup_builder.py --test-release`. It parses every generated sample with Docker Compose and loads it with the targeted app code, without starting containers.

The Pages workflow builds `setup/index.html` into a separate staging directory. It browser-tests those bytes and checks their digest after a manual publication. It copies the checked-in demo unchanged; its in-page setup link arrives with the next stable demo rebuild. No generated builder, screenshot or operator package is checked in. README and Wiki link tests use the staged page before publication, not a potentially older release on Pages.
