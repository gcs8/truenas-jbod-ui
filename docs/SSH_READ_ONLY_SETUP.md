# Read-Only SSH Setup for Live Slot Mapping

## Goal

Give the Docker app enough SSH access to run inventory commands like:

- `glabel status`
- `gmultipath list`
- `zpool status -gP`
- `zpool status -LP`
- `camcontrol devlist -v`
- `sesutil map`
- `sesutil show`

and, optionally, identify-drive commands like:

- `sesutil locate -u /dev/sesN <element> on`
- `sesutil locate -u /dev/sesN <element> off`

while avoiding `root` unless we prove it is actually necessary.

## Safety First

This is the recommended order of operations:

1. Create a dedicated non-root account.
2. Use SSH public-key authentication only.
3. Do not grant `Permit Sudo` yet.
4. Test the required commands one by one.
5. Only loosen permissions if a specific command fails and we understand why.

This is intentionally slower than "just use root", but it is much safer for a
production system.

## Official TrueNAS Guidance

As of April 12, 2026, the official TrueNAS documentation supports these core
principles:

- Use limited-permission accounts and avoid unnecessary root access:
  [Security Recommendations](https://www.truenas.com/docs/solutions/optimizations/security/)
- User accounts support an `SSH Public Key`, `Disable Password`, `Shell`, and
  `Permit Sudo` setting:
  [CORE 13.3 Print View](https://www.truenas.com/docs/core/13.3/coretutorials/printview/)
- The SSH service can disable password authentication globally, which means SSH
  keys are required for all users:
  [SSH Service](https://www.truenas.com/docs/core/13.3/uireference/services/servicesssh/)

Inference from those docs:

- the safest supported starting point is a dedicated user with an SSH public
  key, no sudo, and password authentication disabled
- `scponly` and `nologin` are not appropriate for this app because the app
  needs to execute shell commands remotely

## Recommended Baseline Configuration

### 1. Create a dedicated local group

In the TrueNAS CORE web UI:

- go to `Accounts > Groups`
- create a group such as `jbodmap`

Use a dedicated group so the SSH account does not inherit unrelated access.

### 2. Create a dedicated local user

In the TrueNAS CORE web UI:

- go to `Accounts > Users`
- create a user such as `jbodmap`
- set the primary group to `jbodmap`
- leave auxiliary groups empty unless a specific command later proves it needs one
- set the shell to `sh`
- leave `Permit Sudo` disabled
- paste the public key into `SSH Public Key`

Recommended first attempt:

- set `Disable Password` to `Yes`

Why:

- this blocks password-based logins for the account
- the app is meant to use key-based SSH only

Important caveat:

- the docs clearly describe the password being disabled for password-based access
- key-based SSH with an `SSH Public Key` is the intended companion setup, but on
  your exact build we should still test it before assuming success

If key-based SSH unexpectedly fails with `Disable Password = Yes`, the fallback
is:

- set a long random password
- keep using SSH keys only
- disable password authentication at the SSH service level instead

That is still fairly safe because the SSH daemon will reject password auth.

### 3. Configure the SSH service conservatively

In `Services > SSH`:

- enable SSH
- disable password authentication if your current workflow allows it
- do not enable root password login
- leave extra features off unless you actually need them

For this app, you do not need:

- TCP forwarding
- agent forwarding
- X11 forwarding

If those options are enabled today for other reasons, leave them alone for now.
The important part for the app is key-based login and no blanket sudo.

## Docker Host Key Setup

On the Docker host, keep a dedicated key for this app in:

- `./config/ssh/id_truenas`

and mount it read-only into the container, which the compose file already does.

Use a regular private key file, not a symlink. Its owner must be root or the
UI user (`APP_UID`). On the Docker host use `chmod 600` for owner-only access.
If the non-root UI needs to read a root-owned key, set its group to the
application group (`APP_GID`) and use `chmod 640` instead. Do not grant group
write or any access to other users. Startup and the admin key list report
unsafe permissions; neither changes the file. This does not apply to `.pub` files.

Example OpenSSH key generation on the Docker host:

```bash
ssh-keygen -t ed25519 -f ./config/ssh/id_truenas -C "truenas-jbod-ui"
```

If you want maximum compatibility with older SSH tooling, RSA is also
acceptable:

```bash
ssh-keygen -t rsa -b 4096 -f ./config/ssh/id_truenas -C "truenas-jbod-ui"
```

Paste the public key from:

- `./config/ssh/id_truenas.pub`

into the TrueNAS user's `SSH Public Key` field.

## One-time account setup checks

`POST /api/admin/system-setup/preflight` accepts the same body as bootstrap.
The standalone check requires a trusted host key and does not add one. Inspect
`results` for the host, status, guidance and, on success, `sudo_path` (`middleware`,
`includedir` or `skipped`). Warnings include account creation and sudo grants to review.

On Linux and QuantaStor, **Check setup** summarizes `sudo -l -U` for the
service account. Admin refuses `ALL`, directory and wildcard command grants
and membership in `sudo`, `wheel` or `admin`. A command with the separate word
`ALL` as an argument is refused too, because the listing does not reliably show
where one command ends and the next begins.
Global `Defaults requiretty` can block this check even as root
because setup uses SSH without a terminal. If the listing fails, setup stops.

Check the listed files and unsafe arguments. Setup reports deny rules separately
and shows a fresh command summary after installation. If the listing includes
`SETENV:`, Admin leaves other fragments in place: removing a later rule could
restore the earlier permission to set environment variables.
**Remove other sudo grants for this user** is off by default. It archives only
dedicated fragments with single-command `ALL=(root) NOPASSWD:` lines and an
optional `!requiretty` default. Admin reports the backup directory, validates
with `visudo -c` and restores on failure. A single option may contain `=` or
`\=` (for example, `--set=ident` or `--set\=ident`). Empty values, other
escapes, command lists, continued rules and shared fragments stay for manual
review. Setup gives the reason. `sudo -l` does not identify source files, so
Admin lists possible matches by unsafe command name in remaining files or
reports an unknown source. Check the actual policy before editing it.

On TrueNAS, Admin replaces recognized legacy passwordless commands. Check any
other commands under **Credentials > Users > Edit > Allowed sudo commands with
no password** on SCALE or **Accounts > Users > Edit > Sudo Commands** on CORE.
Do not use an administrator or shared account.

On TrueNAS, setup reads the user's SSH public keys with `user.query` and
merges the selected key through `user.update`, even when sudo setup is off.
It keeps other keys and existing options, and collapses repeated copies of
the selected key with the same options. Linux and QuantaStor append only a
missing key. A different comment does not make a key new.

Use **Check setup** before **Set up the user**. Admin checks the host key and
asks which login methods the server accepts before offering credentials. If
the method is available, it logs in to check the platform, account and sudo
policy without installing anything. Setup repeats the checks on the same SSH
connection it uses for installation. Correct hard failures and check again.
You can retry after a connection error. Account setup always requires a
verified key, even if runtime strict checking is off. Enter each SSH target
in the bootstrap **Host** field separately, including extra hosts and HA nodes. Confirm
the SSH port. For an unknown host, compare the presented SHA256 fingerprint
with a trusted channel before choosing **Trust this host key**. A changed key
blocks setup. Verify the rotation independently before choosing **Replace the
saved host key**. The action checks the key again without logging in and
updates only this endpoint in the app's trust file. Run **Check setup** again.
Restore any temporary SSH settings after setup.

| Code | What to do |
| --- | --- |
| `host_key_rejected` | Verify the fingerprint independently. Use Check setup to trust a new key or confirm a replacement. |
| `auth_password_disabled_scale` | Use key login, or in Credentials > Users edit the setup user (including root). Turn on **SSH Access**. If **Disable Password** is checked, clear it and set a password. Then select **Allow SSH Login with Password (not recommended)**. TrueNAS refuses that option for a user other than root without a valid home directory and login shell. In System > Services > SSH enable **Allow Password Authentication**. |
| `auth_password_disabled_core` | In Services > SSH > Configure enable **Allow Password Authentication** and, for root, **Log in as Root with Password**. |
| `auth_password_disabled_linux` | On Linux or QuantaStor check `PasswordAuthentication`, `PermitRootLogin` for root and `Match` blocks in `/etc/ssh/sshd_config`. Reload sshd after changes. |
| `auth_publickey_disabled` | Check `PubkeyAuthentication` or use another setup account. |
| `auth_failed_credentials` | Verify the username and password or key. For root, also check the platform settings above even if SSH offered password login. |
| `platform_mismatch` | Verify the target and switch Platform to the detected system. |
| `freebsd_unsupported` | Plain FreeBSD is not supported by Linux setup. For TrueNAS CORE, check the `midclt` installation. |
| `scale_midclt_missing`, `core_midclt_missing` | Check Platform and the setup user's PATH for `midclt`. |
| `scale_account_required` | Create or correct the local service account in Credentials > Users with a home under `/mnt` or `/home`. |
| `scale_root_uid` | The account has UID 0, so it is a root account. Use a dedicated service account. |
| `core_account_required` | Use a dedicated local account in Accounts > Users, not a built-in or directory account. |
| `scale_account_unverified`, `core_account_unverified` | Admin could not read the service account from TrueNAS. Check the account in Credentials > Users on SCALE or Accounts > Users on CORE and the setup user's middleware access, then retry. |
| `scale_admin_group` | The account belongs to `builtin_administrators`. Use a dedicated local service account without full admin access. |
| `scale_full_admin` | The account has the `FULL_ADMIN` role, usually through `builtin_administrators` or another group. Use a dedicated local service account without full admin access. |
| `scale_group_sudo` | One of the account's local groups grants sudo commands. Use a dedicated local service account without group sudo grants. |
| `scale_admin_group_missing` | TrueNAS SCALE middleware did not return `builtin_administrators`, so Admin could not verify admin membership. Nothing was changed on the host. |
| `scale_roles_unverified` | Admin could not read the `roles` field returned by TrueNAS SCALE `user.query`. Nothing was changed on the host. |
| `scale_groups_unverified` | Admin could not verify `builtin_administrators` or the service user's local group sudo grants from TrueNAS SCALE middleware. Nothing was changed on the host. |
| `core_account_missing`, `core_home_invalid`, `core_home_outside_mnt` | Provide a Home directory under `/mnt` on a pool for creation or correct the account in Accounts > Users. |
| `sudo_password_required` | Use root or a setup user with passwordless sudo for `sudo -n true` and `sudo -n /bin/sh -s`. |
| `sudo_visudo_required`, `sudo_includedir_missing`, `sudo_includedir_unwritable` | On Linux or QuantaStor check `visudo`, the active includedir in `/etc/sudoers` and root write access to that directory. CORE and SCALE use middleware instead. |
| `linux_admin` | On Linux or QuantaStor, the account has admin rights, or a new account would get them from a group or an existing sudo rule. Change that rule or group, or use a limited account. |
| `user_management_unavailable` | The account doesn't exist and the host has no `useradd`. Install it or create the account yourself. |
| `sudo_no_devices` | Sudo is older than 1.9.10 and the host shows no supported disks or shelves. Check device access. |
| `key_merge_failed` | TrueNAS did not return the account's SSH keys in a readable form. Check the account in TrueNAS. |
| `preflight_failed` | Check the setup user's shell and permissions. Admin could not confirm the checks. |

### If setup stops halfway

**Check setup** finds most problems before anything is changed. A few show up
only once the account exists, such as a sudo rule that names it through an
alias. The SSH key is installed last.

On Linux and QuantaStor, setup then removes what this run created: the account,
its home folder, the key, new folders and the sudo rules. It never removes an
account, home folder, key file or sudo file that was there before. If setup
can't be sure that something is its own, it leaves it. The message lists what is
left and how to remove it. If the connection drops, the message says where to
look on the host.

On TrueNAS nothing is undone. The message names the account that was created or
the key and sudo commands that were already saved.

## First Test Matrix

Before enabling SSH in the app, test each command manually from the Docker host.

Example:

```bash
ssh -i ./config/ssh/id_truenas jbodmap@TRUENAS_HOST 'zpool status -gP'
ssh -i ./config/ssh/id_truenas jbodmap@TRUENAS_HOST 'zpool status -LP'
ssh -i ./config/ssh/id_truenas jbodmap@TRUENAS_HOST 'glabel status'
ssh -i ./config/ssh/id_truenas jbodmap@TRUENAS_HOST 'gmultipath list'
ssh -i ./config/ssh/id_truenas jbodmap@TRUENAS_HOST 'camcontrol devlist -v'
ssh -i ./config/ssh/id_truenas jbodmap@TRUENAS_HOST 'sesutil map'
ssh -i ./config/ssh/id_truenas jbodmap@TRUENAS_HOST 'sesutil show'
```

What we want:

- the login succeeds using the key
- each command returns output without prompting
- no command requires sudo

## SSH connection limits and IPS alerts

Inventory and on-demand SMART reads take turns on the same host connection.
Concurrent requests for the same bays and freshness share one batch, including
its cache write. The app keeps a clean connection idle for up to 90 seconds
and retires it after five minutes. It never shares a login across systems or
settings generations.

The main UI allows **four new TCP connection attempts per host in any rolling
120 seconds** by default. Set `app.ssh_connect_limit_per_120s` in `config.yaml`
(3 to 120) or `APP_SSH_CONNECT_LIMIT_PER_120S` in the app environment. Failed
attempts and alternate addresses count. Opening a channel does not. All ports
on a host share this limit. A settings reload keeps the budget. A restart resets it.

Optional SMART and SES reads leave one attempt for scheduled inventory and one
for locate lights. A locate press uses the system's idle connection if available.
It does not wait for a busy inventory connection. If a new connection would exceed
the limit, `reason=connection_budget` gives the next retry time in the log. The
app reports a refusal before dispatch and never replays a press automatically.
If the idle connection turns out to be dead during the shelf check before a
press, the check is read once more on another connection. A disk sync that finds
the limit used up runs on the idle connection.

After a connection timeout, reset or banner failure, optional reads pause for
300 seconds plus up to 30 seconds of jitter. The SSH part of inventory waits
60 seconds after the first failure, 120 after the next, then 300 after each
further failure. A successful SSH refresh resets this sequence. API and BMC
collection continue on schedule. Each host and port has its own pauses. Look
for `system`, `retry_seconds` and `refresh_retry_seconds` in the warning.

On Linux with `TCP_SYNCNT`, `app.ssh_syn_retries` (`APP_SSH_SYN_RETRIES`) sets
one or two retries. The default is two, targeting at most three SYNs including
the initial request. Linux may add linear retries, so the UI also limits the TCP
connect wait to 1.5 or 2.5 seconds respectively. On a slow link set
`app.ssh_connect_wait_seconds` (`APP_SSH_CONNECT_WAIT_SECONDS`, 1 to 30) for a
longer wait. Linux can still give up earlier once its retries are used up. SSH
negotiation and commands keep their own timeouts. Other platforms retain their
normal TCP settings.

Suricata and UniFi IPS can report legitimate monitoring as **ET SCAN Potential
SSH Scan** (SID 2001219). Check the alert's source address, especially behind
NAT. The app counts attempts per configured host and UI process. An IPS can
count retransmissions and traffic across multiple hosts, aliases or replicas
sharing one source address. If alerts persist, review the source and the
signature with your network administrator. A signature-specific exception for
a dedicated app source also reduces coverage for anything sharing that address.
Keep other IPS protections enabled.

## If a Command Fails

Do not jump straight to `root`.

Instead:

1. Record the exact command.
2. Record the exact stderr or permission error.
3. Keep all other settings unchanged.
4. Decide on the narrowest possible adjustment from there.

Possible outcomes:

- only one hardware command needs more privilege
- all commands work fine as the non-root user
- a root-only path turns out to be required on this specific box

Only the third case justifies even considering root access.

## What Happened On This System

On this specific TrueNAS CORE system, the dedicated non-root account reached a
good middle ground:

- key-based SSH login works
- `/sbin/glabel status` works without sudo
- `gmultipath list` works without sudo
- `/usr/local/sbin/zpool status -gP` works without sudo
- `/usr/local/sbin/zpool status -LP` works without sudo
- `/usr/sbin/sesutil show` and `sesutil map` fail with `Permission denied`
- `/sbin/camcontrol devlist -v` also fails with `Permission denied`

The decisive detail was the device-node permissions:

- `/dev/ses*` and `/dev/xpt0` are owned by `root:operator`
- mode is `020600`

That means adding an auxiliary group alone does not help here because there are
no group read bits to take advantage of. Changing device permissions or devfs
rules would be a broader system-level change than we want for this app.

## Recommended Least-Privilege Escalation

For this hardware, the smallest practical next step is command-limited sudo for
`sesutil`, while still keeping the account non-root and using SSH keys for
login.

Why `sesutil` first:

- `sesutil show` and `sesutil map` are the missing pieces for automatic slot
  mapping
- `glabel` and `zpool` already work as the plain non-root user
- `camcontrol` is useful but optional for this app's first-pass mapping
- `sesutil locate` is only needed if you want the web UI to drive identify LEDs

Important caveat:

- this CORE build matches sudo rules against the full command string
- allowing `/usr/sbin/sesutil` alone was not enough on this box
- the working allow-list needs exact entries such as `/usr/sbin/sesutil map`,
  `/usr/sbin/sesutil show`, and the `sesutil locate` patterns you choose to allow

## CLI Update Path

If the web UI does not expose per-command sudo settings, use the TrueNAS shell
as `root` and update the user through middleware.

First, confirm the middleware user id:

```bash
midclt call user.query '[["username","=","jbodmap"]]'
```

Look for the returned `"id"` field and use that value in the later
`user.update` commands.

Example:

```json
[{"id": 54, "username": "jbodmap", ...}]
```

In that case, replace `USER_ID` below with `54`.

On this system as of April 12, 2026, the app saw:

- middleware user id `54`
- POSIX uid `1012`

Then apply the narrow sudo list and enable the user's sudo permission.

Important detail for this CORE build:

- the live middleware schema exposes `sudo_commands` plus a boolean
  `sudo_nopasswd`
- it does not expose a separate `sudo_commands_nopasswd` field

That means the current working-shaped payload for this system is:

```bash
midclt call user.update USER_ID '{"sudo":true,"sudo_nopasswd":true,"sudo_commands":["/usr/sbin/sesutil map","/usr/sbin/sesutil show"]}'
```

For the default read-only feature set on this CORE box, use this combined
allow-list. The Admin bootstrap installs it by default. Its single write opt-in
adds the identify-light and disk-inventory commands described below.

The anchored command regexes require sudo 1.9.10 or newer. On CORE, the
bootstrap saves this list through `midclt user.update`; it does
not run `visudo -cf` first. Confirm the installed sudo version before using
regex entries. On an older host, enumerate the exact SMART device commands
instead of replacing the regex with a wildcard.

The middleware puts a backslash before every `,`, `:`, `=` and `\` when it
writes these entries to sudoers. Inside a regex that breaks an interval such as
`{0,2}` (#943), so the CORE SMART entries use two optional path groups and no
`:`. Keep entries free of those characters inside a regex. After applying,
check each app command as the service user, for example
`sudo -n -l /usr/local/sbin/smartctl -x -j /dev/da0`.

The admin bootstrap looks the CORE account up through the middleware. If it is
missing and **Home directory** is filled in with a folder on a pool (for example
`/mnt/tank/home/jbodmap`), bootstrap creates it with one `midclt call
user.create` (shell `sh`, password disabled, SMB off, the app's SSH key). It then
installs the key and applies the default read-only list below. Selecting the one
write opt-in adds only LED identify and disk-inventory actions. Or create the
account yourself in Accounts > Users with a home directory under `/mnt`, shell
`sh`, Disable Password on and the app's SSH public key. An existing account
keeps its home.
If the account is missing and Home directory is blank, or its home is not under
`/mnt`, bootstrap stops before changing anything.

```bash
midclt call user.update USER_ID '{"sudo":true,"sudo_nopasswd":true,"sudo_commands":["/usr/sbin/sesutil map","/usr/sbin/sesutil show","/sbin/camcontrol devlist -v","/usr/local/sbin/smartctl ^-x -j /dev/[A-Za-z0-9_+-][A-Za-z0-9_.+-]*(/[A-Za-z0-9_+-][A-Za-z0-9_.+-]*)?(/[A-Za-z0-9_+-][A-Za-z0-9_.+-]*)?$","/usr/local/sbin/smartctl ^-x /dev/[A-Za-z0-9_+-][A-Za-z0-9_.+-]*(/[A-Za-z0-9_+-][A-Za-z0-9_.+-]*)?(/[A-Za-z0-9_+-][A-Za-z0-9_.+-]*)?$","/usr/sbin/mprutil show adapter","/usr/sbin/mprutil show adapters","/usr/sbin/mprutil show all","/usr/sbin/mprutil show devices","/usr/sbin/mprutil show enclosures","/usr/sbin/mprutil show expanders","/usr/sbin/mprutil show iocfacts","/usr/sbin/mprutil ^-u [0-9]+ show adapter$","/usr/sbin/mprutil ^-u [0-9]+ show all$","/usr/sbin/mprutil ^-u [0-9]+ show devices$","/usr/sbin/mprutil ^-u [0-9]+ show enclosures$","/usr/sbin/mprutil ^-u [0-9]+ show expanders$","/usr/sbin/mprutil ^-u [0-9]+ show iocfacts$","/usr/local/sbin/dmidecode -t slot","/usr/bin/tail -n 4000 /var/log/messages","/sbin/camcontrol ^smpcmd pass[0-9]+ -r 12 40[{][}]11[{][}]06[{][}]02[{][}]00[{][}]00[{][}]00[{][}]00[{][}]00([{][}][0-9a-e][0-9a-f]|[{][}]f[0-9a-e])[{][}]00[{][}]00 -R 28 -$","/usr/local/bin/midclt ^call core[.]get_jobs [[][[]\"id\",\"=\",[0-9]+[]][]]$"]}'
```

That read-only list enables:

- SSH slot mapping through `sesutil map`
- SSH slot metadata overlay through `sesutil show`
- multipath controller labels such as `mpr0` and `mpr1` through
  `camcontrol devlist -v`
- on-demand per-slot SMART detail through `smartctl`
- SAS fabric/topology diagnostics through read-only `mprutil` commands,
  including per-HBA `mprutil -u N show ...` reads
- SAS expander PHY error counters through one `camcontrol smpcmd` rule that
  admits only REPORT PHY ERROR LOG for any pass device and PHY 00h-FEh (#941).
  Without it Storage Fabric says the counters are not available (permission
  not granted).
- HBA PCIe slot labels through read-only `dmidecode -t slot` output joined to
  `pciconf -lv` PCI addresses
- MPR kernel PCI topology hints through filtered `sysctl dev.mpr.N.%location`
  and `%parent` output
- recent SAS/CAM kernel event evidence through a filtered `/var/log/messages`
  read with `dmesg` fallback. If `/var/log/messages` is readable by the
  service user, no sudo is used; if it is root-only, timestamped syslog rows
  require the narrow `/usr/bin/tail -n 4000 /var/log/messages` permission.
  Without that permission, the app still falls back to `dmesg -a` event order.

Selecting the write opt-in also grants `sesutil locate` and the
`disk.multipath_sync` and `disk.sync_all` middleware calls. Those grants enable
identify LEDs and the disk-inventory sync actions in the enclosure header;
`core.get_jobs` polling remains in the default read-only list. See "Disk
Inventory Sync Grants" below.

On `The-Archive` as of May 19, 2026:

- `midclt` rejects nonexistent command paths in `sudo_commands`
- `/usr/local/sbin/smartctl` exists
- `/usr/sbin/smartctl` does not exist
- `/usr/sbin/mprutil` exists
- `/var/log/messages` is `0600 root:wheel`, so wall-clock MPR/CAM timestamps
  need the narrow `/usr/bin/tail -n 4000 /var/log/messages` sudo entry

So the working host-specific allow-list above includes only the
`/usr/local/sbin/smartctl` entries. On another CORE build, check the real path
first, for example with:

```bash
find /usr -name smartctl
```

The write opt-in's `sesutil locate` entries and the read-only per-HBA
`mprutil -u N show ...` entries are anchored regexes, not shell wildcards. Sudo
joins the arguments with spaces before it matches a wildcard, so an entry such
as `mprutil -u * show adapter` also
admitted `mprutil -u 0 flash save /tmp/file show adapter`. The anchored forms
admit only a numeric unit, `/dev/sesN`, and a numeric element, with nothing
after the final word. Like the SMART entries they need sudo 1.9.10 or newer.
Parser coverage pins multi-digit adapter units such as `mpr10`.

## Important Behavior On This CORE Build

On `The-Archive` as of May 19, 2026, the middleware accepts:

- `sudo=true`
- `sudo_nopasswd=true`
- exact `sudo_commands` entries for `sesutil`, `camcontrol`,
  `/usr/local/sbin/smartctl`, and read-only `mprutil` diagnostics

and the resulting SSH behavior now supports passwordless command-limited sudo:

- `su - jbodmap -c 'sudo -n /usr/local/sbin/smartctl -x -j /dev/da95'`
  returns SMART JSON successfully
- app-path probes such as `sudo -n /usr/sbin/mprutil -u 1 show expanders`
  return SAS topology data successfully

What still matters on this same system:

- `sudo_commands=["/usr/sbin/sesutil"]` is too broad in the wrong way and does
  not match the exact subcommands we need
- `sesutil locate` still needs to be matched explicitly enough for your chosen
  sudo pattern
- `sudo=false` with `sudo_commands=[...]` still produces `not allowed to execute`
- `sudo -n` still fails immediately if `sudo_nopasswd=false`
- `midclt` rejects nonexistent command paths such as `/usr/sbin/smartctl` on
  this host

Because of that, the preferred least-privilege path on this system is:

1. keep the dedicated non-root key-based SSH user
2. set `sudo=true`
3. set `sudo_nopasswd=true`
4. keep `sudo_commands` restricted to the exact SES, `camcontrol`,
   `smartctl`, and read-only `mprutil` commands needed
5. use only command paths that actually exist on the host
6. validate with `sudo -n` before relying on the app

That preserves the narrow command list while removing the need to store or
prompt for a sudo password on this host.

## Last-Resort Root Option

If one or more required commands provably cannot run under a non-root account on
your TrueNAS CORE system, the last-resort fallback is:

- a dedicated SSH key for `root`
- password login disabled
- the app configured to use only the documented inventory commands

Even then, do not test write actions from SSH. The app's SSH layer is intended
for read-only enrichment only, except for chassis identify LEDs when you
explicitly choose to enable `sesutil locate`.

This is not the preferred plan. It is the fallback only if the least-privilege
approach fails on your hardware.

## Suggested App Settings After SSH Works

Once manual SSH tests succeed, set:

```env
SSH_ENABLED=true
SSH_HOST=truenas-core-a.example.local
SSH_PORT=22
SSH_USER=jbodmap
SSH_KEY_PATH=/run/ssh/id_truenas
SSH_PASSWORD=
SSH_STRICT_HOST_KEY_CHECKING=true
```

If the appliance only exposes password SSH, set `SSH_PASSWORD` and leave
`SSH_KEY_PATH` empty.

By default the app checks host keys against `known_hosts` in its own data directory
(`/app/data/known_hosts` in the container), derived from the runtime layout.
To keep them somewhere else, such as a host bind mount instead of the data
volume, set `ssh.known_hosts_path` in `config.yaml` (top level, or per system
under `systems[].ssh`) or `SSH_KNOWN_HOSTS_PATH` in `.env`:

```env
SSH_KNOWN_HOSTS_PATH=/app/ssh-trust/known_hosts
```

A system without its own value uses the top-level path. Leaving the setting
unset, blank, or at the `/app/data/known_hosts` default keeps the derived
file. Admin preserves per-system paths when you save a system. Setup requests
cannot choose the file.

The UI checks each configured file separately. When all enabled SSH systems
sharing it use strict host-key checking, the UI only needs read access.
Before mounting the trust folder read-only in the UI, make sure the file
exists. It can be empty. Give Admin write access to the folder and use
**Trust this host key** after verifying the fingerprint.

If any enabled SSH system sharing the file pins new keys automatically, a
read-only file still lets SSH check existing keys, but the UI warns and
`/healthz` reports `degraded` (HTTP 200). In either mode, an unreadable file,
a directory instead of a regular file, a missing folder, or a missing file in
an unwritable folder causes `down` (HTTP 503).

The current default already uses:

- `SSH_STRICT_HOST_KEY_CHECKING=true`

Strict mode uses `RejectPolicy`: an unknown host key is rejected, including on
the first connection. Keep strict checking enabled. Obtain the fingerprint
through a trusted channel, compare it with the scanned key, and preload the
verified key using the [SSH trust preload procedure](../wiki/SSH-Setup-and-Sudo.md).
Use that target's configured host and port, default `22`, for the scan. A custom
port needs its own `[host]:port` trust entry; a port-22 scan does not preload it.
Install it in the application's effective `ssh.known_hosts_path`, normally
`/app/data/known_hosts` inside the container and `data/known_hosts` on the host.
Accepting a key in a shell user's `~/.ssh/known_hosts` does not populate the
application's trust file. Verify each configured host and HA node separately.

`SSH_STRICT_HOST_KEY_CHECKING=false` is a separate opt-in TOFU mode. With a
configured known-hosts path, it pins an unknown key on first use and checks
later connections against the saved key. That first observation is not trusted
fingerprint verification. Without a known-hosts path, it still rejects unknown
keys. Do not disable strict checking as a substitute for verified preload.

For this system, the preferred SSH command list is:

```yaml
commands:
  - /sbin/glabel status
  - /usr/local/sbin/zpool status -gP
  - /usr/local/sbin/zpool status -LP
  - gmultipath list
  - sudo -n /sbin/camcontrol devlist -v
  - sudo -n /usr/sbin/sesutil map
  - sudo -n /usr/sbin/sesutil show
  - sudo -n /usr/sbin/mprutil show adapters
  - sudo -n /usr/sbin/mprutil show adapter
  - sudo -n /usr/sbin/mprutil show devices
  - sudo -n /usr/sbin/mprutil show enclosures
  - sudo -n /usr/sbin/mprutil show expanders
  - sudo -n /usr/sbin/mprutil show iocfacts
  - /usr/sbin/pciconf -lv
  - sysctl -a 2>/dev/null | egrep '^dev\.mpr\.[0-9]+\.%(location|parent):' || true
  - sudo -n /usr/local/sbin/dmidecode -t slot
  - messages=$({ tail -n 4000 /var/log/messages 2>/dev/null || sudo -n /usr/bin/tail -n 4000 /var/log/messages 2>/dev/null || true; } | egrep '(mpr[0-9]+:|\(da[0-9]+:mpr[0-9]+:)' || true); if [ -n "$messages" ]; then printf '%s\n' "$messages" | tail -n 400; else dmesg -a | egrep '(mpr[0-9]+:|\(da[0-9]+:mpr[0-9]+:)' | tail -n 400; fi
```

`ssh.commands` is an execution list, not a permission allowlist. Every configured
command runs during inventory collection and runs again on later refreshes.
Keep this standing list read-only. Never append locator writes to it.

`camcontrol devlist -v` labels multipath member paths with controller names
such as `mpr0` and `mpr1`. `mprutil` adds the read-only controller, expander,
enclosure, and per-HBA source material needed by the SAS fabric/topology view.
`pciconf -lv` plus `dmidecode -t slot` labels HBAs with physical motherboard
slots such as `CPU2 SLOT1 PCI-E 3.0 X8`. The filtered `sysctl` command adds
kernel PCI topology hints like `dbsf=pci0:130:0:0`; its `slot=0` field is the
PCI device slot/function address, not the motherboard slot label. The filtered
`/var/log/messages` command adds timestamped recent kernel evidence such as
IOC terminations, CAM errors, retries, NAKs, timeouts, and connection loss.
When the file is root-only, the command uses the narrow
`/usr/bin/tail -n 4000 /var/log/messages` sudo allow-list entry; when that is
not available, the same command falls back to `dmesg -a` event order.

If another TrueNAS CORE build requires passworded command-limited sudo instead
of `nopasswd`, keep the same command list and also set:

```env
SSH_SUDO_PASSWORD=your-long-random-password
```

### On-demand locator actions only

Prefer the explicit, capability-gated UI action for Identify. A manual locator
command is a hardware write, not an inventory probe. Before each manual action,
verify the current system, enclosure, SES device, and element against the
intended physical disk. Stop if that mapping is uncertain or has changed.
Use only the verified target, never a device or element copied from an example.

For an operator-requested manual action, substitute that verified SES device
and element in the command shape below. Run `on` only when requested, then
`off` for the same verified target when finished. Do not put either command in
`ssh.commands`, a refresh script, or a standing collection job.

```text
sudo -n /usr/sbin/sesutil locate -u <verified-SES-device> <verified-element> on
sudo -n /usr/sbin/sesutil locate -u <verified-SES-device> <verified-element> off
```

## Practical Recommendation for Your System

Start with this exact stance:

- non-root user
- key-only SSH
- `Permit Sudo` off at first
- no extra groups
- test the five inventory commands one at a time

If `sesutil` alone is the blocker, prefer command-limited sudo for the exact
`sesutil` subcommands over broader alternatives such as root SSH or devfs
changes.

If that works, it is the best outcome.

If it partly works, we adjust only where needed.

If it does not work at all, then and only then do we discuss a tightly
controlled root fallback.

## SCALE Linux SES Unlock

The SCALE path is different from CORE:

- there is no `sesutil`
- Linux SES access typically goes through `sg_ses`
- richer per-slot SMART data can come from `smartctl`
- enclosure device nodes may be `/dev/sgN`
- on the tested SCALE host, the enclosure SG nodes were owned by `root:root`
  with mode `0600`

That last point matters because it means adding `jbodmap` to a broader group
such as `disk` does not solve the problem. The least-privilege path is
command-limited sudo for the exact `sg_ses` probes the app needs.

### What We Observed On The SCALE Box

On the tested SCALE system:

- SSH as `jbodmap` worked
- `/usr/bin/lsscsi -g -t` identified the live enclosure SG devices and their
  SAS transport addresses:
  - Front 24 Bay through `/dev/sg26`
  - Rear 12 Bay through `/dev/sg37`
- direct reads like `sg_ses -p aes /dev/sg26` failed with `Permission denied`
- direct `smartctl` reads against disk devices also needed elevated access
- the API key and the `jbodmap` shell account were able to read inventory but
  not modify user permissions directly

This means the unlock step must be performed by a true SCALE admin in the UI or
from a root shell on the appliance.

### Recommended SCALE Sudo Allow-List

Create a dedicated local service account in TrueNAS with a home under `/mnt`
or `/home`. Bootstrap stops before installing the key if it cannot find a
suitable account. SCALE regenerates sudoers from middleware, so a file under
`/etc/sudoers.d` is not a persistent grant. Admin uses `user.query` to find
the middleware ID, then `user.update` to replace `sudo_commands_nopasswd`.
Review the existing list first. Admin confirms the account and command list
with a second `user.query` before recording a verified grant.

Use the anchored `sg_ses` and `smartctl` grants from the generated SCALE policy
in [SSH Setup and Sudo](../wiki/SSH-Setup-and-Sudo.md). Do not grant reads of
specific devices such as `/dev/sg26`: `sg` numbers can change after a reboot or
disk change, and the grant then covers a disk instead of the enclosure.

Do not add the bare `/usr/bin/sg_ses` or `/usr/sbin/smartctl` executables to
`Allowed sudo commands` or `Allowed Sudo Commands (No Password)`. A bare entry
accepts any arguments, including writing SES control pages, powering off a bay
and starting SMART self-tests. Enter the anchored lines from the generated
policy in the no-password list and leave the password list empty; the app always
uses `sudo -n`.

The anchored `smartctl` grants let the app run one-off commands such as:

```bash
sudo -n /usr/sbin/smartctl -x -j /dev/sdc
```

The app uses that JSON path to surface:

- current temperature
- last SMART self-test type and status
- last SMART self-test lifetime hours
- power-on hours and days
- logical and physical block size

If you want SSH identify LED control from the app on SCALE, add exact write
commands after validating the safe `sg_ses` syntax for the target backplanes.
On this host the app was validated with:

```bash
sudo -n /usr/bin/sg_ses --dev-slot-num=0 --set=ident /dev/sg26
sudo -n /usr/bin/sg_ses --dev-slot-num=0 --clear=ident /dev/sg26
sudo -n /usr/bin/sg_ses --dev-slot-num=0 --set=ident /dev/sg37
sudo -n /usr/bin/sg_ses --dev-slot-num=0 --clear=ident /dev/sg37
```

For write access, select **Allow identify lights and TrueNAS disk inventory
sync** and review the full `midclt` command in Admin. Do not pre-escape the
command arguments. SCALE escapes them when generating sudoers. The default
read-only policy omits the two `sg_ses` identify entries and `disk.sync_all`
while retaining the bounded `core.get_jobs` poll.

Do not grant the bare `/usr/bin/sg_ses` executable or use a trailing `/dev/sg*`
argument glob. Sudo globs can consume spaces and trailing options; keep the
anchored argument regexes above or enumerate exact device commands.

The `/usr/bin/midclt call disk.sync_all` entry is needed only when the write
opt-in enables **Full disk sync** on SCALE. The bounded `core.get_jobs` poll is
read-only and stays in the default policy; see "Disk Inventory Sync Grants"
below.

### Example SCALE SSH Commands

For a first-pass SCALE config that combines inventory with Linux SES reads, the
SSH command list should look like:

```yaml
commands:
  - /usr/sbin/zpool status -gP
  - /usr/bin/lsblk --json --bytes --output NAME,KNAME,PATH,TYPE,SIZE,MODEL,SERIAL,WWN,TRAN,HCTL,PKNAME,MOUNTPOINTS,FSTYPE,UUID,PARTUUID,LOG-SEC,PHY-SEC
  - /usr/bin/lsscsi -g
  - /usr/bin/lsscsi -g -t
  - /usr/sbin/nvme list-subsys -o json 2>/dev/null || /usr/bin/nvme list-subsys -o json 2>/dev/null || true
```

The app runs `sg_ses -p aes`, `-p ec` and `--join --filter` against every SES
device it finds on each refresh, so those reads do not belong in the standing
list. `sg` numbers can change after a reboot or disk change; a saved
`/dev/sgN` line can end up reading a disk or CD-ROM. On SCALE and QuantaStor the
app skips such saved lines and adds one refresh warning that names how many it
skipped. The sudo rules for those reads are still needed.

The app also runs one fixed `/usr/bin/python3 -I -c` read-only SAS transport
survey automatically on SCALE and Linux. It reads only the SAS transport
classes and associated SCSI host attributes in sysfs, without sudo, SMP tools
or writes. No sudoers or admin bootstrap grant is needed, and Python must not
be added to sudoers. A restricted SSH command gateway must admit only the exact
`SAS_TRANSPORT_COMMAND` in `app/services/linux_sas_transport_read.py`, not a
general Python or shell command. The standing command list stays unchanged.

The survey caps rows at 4096, each directory at 2048 entries, directory visits
at 32768, each attribute at 512 bytes, total attribute/output bytes at 2 MiB
and elapsed read time at 10 seconds. A cap or unreadable directory refuses the
whole transport survey. Missing, denied, unlinked or `Unknown` PHY values stay
not read, not zero. SES-only visibility and its warning remain when transport
evidence is absent or refused.

`smartctl` does not need to be added to the standing SSH command list above.
The app runs it on demand for the selected slot, but the user still needs sudo
permission for `/usr/sbin/smartctl` on the SCALE host.

`sg_ses` identify-control commands also do not need to be in the standing SSH
command list above. The app runs them on demand when a user clicks `Identify
On` or `Identify Off / Clear`, but the user still needs the corresponding sudo
permission for `/usr/bin/sg_ses` on the SCALE host.

If this SCALE build requires passworded command-limited sudo instead of
`nopasswd`, keep the exact same command list and set:

```env
SSH_SUDO_PASSWORD=your-long-random-password
```

## Linux and QuantaStor sudo versions

With sudo rules enabled, **Check setup** reports `sudo_version` and `sudo_mode`
on each successful Linux or QuantaStor result. If the sudo front end and
sudoers policy plugin report different versions, setup uses the older one.
The preview shows the regex policy for sudo 1.9.10 or newer. It does not
query the host.

For older or unknown versions, setup installs **exact per-device rules** for
supported devices present on that host. **Re-run setup after adding or replacing
disks**, changing shelves, renumbering physical devices or changing the
installed `smartctl` paths. Repeat on each affected HA node. Rules follow
paths, not disk identities. The permissions receipt does not track individual
devices. Never substitute a wildcard: sudo matches arguments
as a single string, including spaces.

Exact mode refuses to install a policy if it finds no supported devices, even
when `mdadm` is available. With identify enabled, setup skips known storage
nodes without enclosure services and reads `sg_ses -p aes` for possible
shelves. It grants set and clear only for reported device slots. If it finds
disks but no SES slots, setup installs and records read-only access and reports
that identify lights are unavailable. Some shelves mark empty bays as invalid
and report no slot number for them. Such a bay gets no light rule until it holds
a disk and setup runs again. If a shelf does not answer in time, the setup
result names it: check the shelf, then run setup again. Both modes validate the fragment with
`visudo -cf` before installation and check the active policy afterwards.

**QuantaStor multipath SMART:** the SSH reader checks sysfs on the target
node without sudo only when it has a usable SCSI ID or logical unit ID.
If the disk is encrypted, the encryption layer must have
exactly one slave, a whole multipath map. The reader checks the map WWID
against the selected disk's SCSI ID or logical unit ID before running SMART
on a physical `sd` disk. If several paths exist, it selects the first running
path in lexical name order (`sdaa` before `sdb`). A reused mapper number
on a partner node is not an identity match. A restricted SSH gateway must
allow the read-only lookup.

Exact mode grants SMART only for installed executables. The 4096-rule limit
includes identify slots. Multipath maps and aliases consume no additional
rules: the reader uses the existing physical paths. A change to mapper
numbers alone does not require setup. If you hit the limit, upgrade sudo
where available and rerun setup on each affected node.

## Generic Linux NVMe Notes

For generic Linux hosts that are inventory-only and do not expose SES devices,
the app can still build profile-driven slot views and richer NVMe slot detail
through SSH.

This Ubuntu `mdadm` / NVMe example requires sudo 1.9.10 or newer. Use
exact per-device commands on an older host.

```bash
jbodmap ALL=(root) NOPASSWD: /usr/sbin/smartctl ^-x -j /dev/nvme[0-9]+n[0-9]+$
jbodmap ALL=(root) NOPASSWD: /usr/sbin/nvme ^smart-log -o json /dev/nvme[0-9]+$
jbodmap ALL=(root) NOPASSWD: /usr/sbin/nvme ^id-ctrl -o json /dev/nvme[0-9]+$
jbodmap ALL=(root) NOPASSWD: /usr/sbin/nvme ^id-ns -o json /dev/nvme[0-9]+n[0-9]+$
jbodmap ALL=(root) NOPASSWD: /usr/bin/lsblk --json --bytes --output NAME\,KNAME\,PATH\,TYPE\,SIZE\,MODEL\,SERIAL\,WWN\,TRAN\,HCTL\,PKNAME\,MOUNTPOINTS\,FSTYPE\,UUID\,PARTUUID\,LOG-SEC\,PHY-SEC
jbodmap ALL=(root) NOPASSWD: /usr/sbin/mdadm --detail --scan
jbodmap ALL=(root) NOPASSWD: /usr/sbin/mdadm ^--detail /dev/md[0-9]+$
```

The `lsblk` line grants the exact column list the app requests; sudoers needs
each comma in an argument escaped as `\,`. Do not shorten it to a trailing
`--output *` or `/dev/md*` glob: sudo globs can consume spaces and further
options.

`nvme list-subsys -o json` may work without sudo and is useful for controller
and PCIe-path discovery. The app treats the standing subsystem probe as an
optional enrichment source, so the guarded command form above can safely return
empty output on hosts without `nvme-cli` or NVMe media. The privileged `nvme`
commands above are only needed for on-demand controller-native enrichment such
as firmware revision, protocol version, namespace GUIDs, and warning/critical
temperature thresholds.

## Disk Inventory Sync Grants

The enclosure header's **TrueNAS disk inventory** actions (issue #357) ask the
TrueNAS middleware to re-read its disk table over the same SSH channel used for
`sesutil` and `sg_ses`. The bounded `core.get_jobs` polling entries are part of
the default read-only policy. The admin bootstrap adds the
`disk.multipath_sync` and `disk.sync_all` write entries only when the single
write opt-in is selected:

```text
# CORE write opt-in (the bracket classes avoid TrueNAS escaping POSIX regex backslashes)
/usr/local/bin/midclt call disk.multipath_sync
/usr/local/bin/midclt call disk.sync_all
# CORE default read-only poll
/usr/local/bin/midclt ^call core[.]get_jobs [[][[]"id","=",[0-9]+[]][]]$

# SCALE write opt-in
/usr/bin/midclt call disk.sync_all
# SCALE default read-only poll
/usr/bin/midclt ^call core[.]get_jobs [[][[]"id","=",[0-9]+[]][]]$
```

- `disk.multipath_sync` is CORE only. It rebuilds the middleware multipath
  table from the kernel's `gmultipath` geoms and returns when that rebuild
  finishes. The app bounds that command with
  `APP_DISK_INVENTORY_SYNC_TIMEOUT_SECONDS` rather than the shorter generic SSH
  command timeout.
- `disk.sync_all` re-reads every disk into the middleware inventory as a job.
  The app then polls `core.get_jobs '[["id","=",<job id>]]'` until the job is
  terminal or `APP_DISK_INVENTORY_SYNC_TIMEOUT_SECONDS` (default 180) passes.
  The backslash-free anchored argument regex survives TrueNAS sudoers rendering
  and admits only that numeric-ID filter with no trailing arguments. No other
  `midclt` method is granted.
- Neither call touches pools or data. The runbook is
  `docs/DISK_REPLACEMENT_CORE_MULTIPATH.md`.

## Quantastor HA SES Notes

On the validated Quantastor `SSG-2028R-DE2CR24L` cluster, the documented REST
and `qs` identify operations are still being rejected by the active LSI
controller path. The working LED path is currently:

- SSH `qs disk-list`, `qs hw-disk-list`, and `qs hw-enclosure-list` for
  appliance inventory enrichment
- SSH `smartctl` for verified per-disk SMART detail
- SSH `sg_ses` for live SES slot state and identify LED control

The bounded sudoers entries for `jbodmap` are:

```bash
Defaults:jbodmap !requiretty
jbodmap ALL=(root) NOPASSWD: /usr/bin/sg_ses ^-p aes /dev/sg[0-9]+$
jbodmap ALL=(root) NOPASSWD: /usr/bin/sg_ses ^-p ec /dev/sg[0-9]+$
jbodmap ALL=(root) NOPASSWD: /usr/bin/sg_ses ^--join --filter /dev/sg[0-9]+$
jbodmap ALL=(root) NOPASSWD: /usr/bin/sg_ses ^--dev-slot-num=[0-9]+ --set=ident /dev/sg[0-9]+$
jbodmap ALL=(root) NOPASSWD: /usr/bin/sg_ses ^--dev-slot-num=[0-9]+ --clear=ident /dev/sg[0-9]+$
jbodmap ALL=(root) NOPASSWD: /usr/sbin/smartctl ^-x -j /dev/sd[a-z]+$
jbodmap ALL=(root) NOPASSWD: /usr/sbin/smartctl ^-x /dev/sd[a-z]+$
jbodmap ALL=(root) NOPASSWD: /usr/sbin/smartctl ^-x -j /dev/disk/by-id/scsi-[A-Za-z0-9_.:+-]+$
jbodmap ALL=(root) NOPASSWD: /usr/sbin/smartctl ^-x /dev/disk/by-id/scsi-[A-Za-z0-9_.:+-]+$
```

One node on that cluster currently exposes the real SES device, while the peer
node only exposes the broken short-status view. If your Quantastor HA chassis
behaves the same way, keep the selected app view on whichever storage system
you want, but include the working node in `ssh.extra_hosts` so the app can fall
through to the usable `sg_ses` controller host for LED control.
