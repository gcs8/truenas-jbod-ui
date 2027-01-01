# SSH setup and sudo

The app starts with the TrueNAS API alone. Add SSH after that startup works when
you want richer inventory, SMART detail, topology evidence, or supported LED
controls. SSH is optional enrichment and increases the host access available to
the app.

The short version:

- use a dedicated non-root user
- use SSH keys, not passwords
- allow only the exact commands you need
- start narrow and widen only when a real feature needs it

Current ESXi support is the exception to that pattern: it is SSH-only,
read-only, and intentionally skips the Linux bootstrap/sudo flow. On the
validated ESXi host the saved SSH user stays `root`, and the app uses direct
read-only runtime commands instead of trying to synthesize Linux sudo rules.
If the host is using password auth, leave `key_path` blank and use Admin's
`Password only (no key)` mode instead of forcing a fake key path.

## Recommended SSH user pattern

- username: `jbodmap`
- shell access only if you need it
- public key auth
- command-limited sudo

## Good default SSH material

On the Docker host:

- private key in `./config/ssh/id_truenas`
- pinned host keys in `./data/known_hosts` by default

Use a regular private key file owned by root or `APP_UID`. Set mode `0600` for
owner-only access, or `0640` with group `APP_GID` when the non-root UI needs
to read a root-owned key. The UI health check and admin key list warn about
unsafe ownership, permissions or a symlink. Correct the file on the Docker
host; the app does not change it.

By default the known-hosts location is derived from the runtime layout. Inside
the default container layout the derived file is `/app/data/known_hosts`. To
keep pinned keys in a host bind mount instead, set `ssh.known_hosts_path` (top
level or per system) or `SSH_KNOWN_HOSTS_PATH`. The folder must exist. The
examples below use `data/known_hosts`; substitute your host path if you set one.

If every enabled SSH system using the file checks host keys strictly, the UI
can mount the trust folder read-only. The file must exist before mounting the
folder read-only, even if it is empty. Give Admin write access to the folder
to save verified keys with **Trust this host key**. If any enabled SSH system
using that file automatically pins new keys, the UI needs write access too.
Otherwise it warns and `/healthz` reports `degraded` even though existing keys
can still be checked.

Strict checking rejects an unknown key, so preload and verify every SSH target
before enabling the system. Get each fingerprint through a trusted channel, then
compare it with the scan before installation. This example preserves the
configured non-root service ownership and group readability. Run it from the
deployment directory. If `.env` overrides `APP_UID` or `APP_GID`, export the
same values in this shell first. Set `ssh_host` to the exact configured `ssh.host`
and `ssh_port` to its configured `ssh.port`, default `22`. Use the bare address
for IPv6, without brackets. Do not use a different hostname alias or scan port 22
when the app connects to a custom port.

```bash
app_uid="${APP_UID:-10001}"
app_gid="${APP_GID:-10001}"
ssh_host="storage-host.example.test"
ssh_port=22  # Replace with the configured port, for example 2222.
known_hosts_scan="$(mktemp)"
known_hosts_merged="$(mktemp)"
trap 'rm -f "$known_hosts_scan" "$known_hosts_merged"' EXIT
ssh-keyscan -H -p "$ssh_port" "$ssh_host" > "$known_hosts_scan"
ssh-keygen -lf "$known_hosts_scan"
# Compare every fingerprint with the trusted-channel value before approval.
read -r -p 'Fingerprints verified through a trusted channel? Type yes: ' verified
[ "$verified" = yes ] || exit 1
if sudo test -f data/known_hosts; then
  sudo cat data/known_hosts > "$known_hosts_merged"
fi
cat "$known_hosts_scan" >> "$known_hosts_merged"
sudo install -o "$app_uid" -g "$app_gid" -m 0660 "$known_hosts_merged" data/known_hosts
rm -f "$known_hosts_scan" "$known_hosts_merged"
trap - EXIT
```

Repeat the block for every configured host, port, and HA node. Port 22 uses the
host name as the known-hosts identity; a non-default port uses `[host]:port`,
including `[2001:db8::1]:2222` for IPv6. `ssh-keyscan -H -p` hashes that same
identity; the app's SSH client looks it up using its configured host and port.
The scan is not trusted by itself. Never automate the approval or install keys
whose fingerprints have not been verified through a trusted channel.

Each run copies the existing pinned keys into the merged temporary file before
appending the newly verified scan. Install into the application's effective
known-hosts file, not the shell user's `~/.ssh/known_hosts`. Do not use a
root-owned `0600` file; the non-root UI process cannot read it.

In app config:

```yaml
ssh:
  enabled: true
  host: storage-host.example.test
  port: 22
  user: jbodmap
  key_path: /run/ssh/id_truenas
  password: ""
  strict_host_key_checking: true
```

If the appliance only supports password SSH, set `ssh.password` and leave
`key_path` empty or unset. Strict host-key checking still needs the verified
preload above.

For example, a CORE config may use host: `truenas-core-a.example.test`. Verify
and preload the key for the actual host name in your own config.

For ESXi specifically, password-only auth is a normal supported case:

```yaml
ssh:
  enabled: true
  host: esxi-host.example.test
  user: root
  key_path: ""
  password: "your-esxi-root-password"
```

In Admin, **Check SSH connection** shows the host key and saves it once you trust
it, so you don't need the script above. Later connections must match that key. A
key mismatch fails closed; verify the host before replacing its entry.

## CORE command ideas

```text
/sbin/glabel status
/usr/local/sbin/zpool status -gP
/usr/local/sbin/zpool status -LP
gmultipath list
sudo -n /usr/sbin/sesutil map
sudo -n /usr/sbin/sesutil show
sudo -n /sbin/camcontrol devlist -v
sudo -n /usr/sbin/mprutil show adapters
sudo -n /usr/sbin/mprutil show adapter
sudo -n /usr/sbin/mprutil show devices
sudo -n /usr/sbin/mprutil show enclosures
sudo -n /usr/sbin/mprutil show expanders
sudo -n /usr/sbin/mprutil show iocfacts
/usr/sbin/pciconf -lv
sysctl -a 2>/dev/null | egrep '^dev\.mpr\.[0-9]+\.%(location|parent):' || true
sudo -n /usr/local/sbin/dmidecode -t slot
messages=$({ tail -n 4000 /var/log/messages 2>/dev/null || sudo -n /usr/bin/tail -n 4000 /var/log/messages 2>/dev/null || true; } | egrep '(mpr[0-9]+:|\(da[0-9]+:mpr[0-9]+:)' || true); if [ -n "$messages" ]; then printf '%s\n' "$messages" | tail -n 400; else dmesg -a | egrep '(mpr[0-9]+:|\(da[0-9]+:mpr[0-9]+:)' | tail -n 400; fi
```

The `pciconf` and `sysctl` lines are normal read-only user commands.
`/var/log/messages` adds timestamped recent MPR/CAM kernel fault evidence when
the file is readable or the user has the narrow
`/usr/bin/tail -n 4000 /var/log/messages` sudo entry; otherwise the same probe
falls back to `dmesg -a` event order. `pciconf` gives the HBA PCI bus address,
filtered `sysctl` adds kernel PCI topology hints such as
`dbsf=pci0:130:0:0`, and `dmidecode -t slot` needs sudo on CORE so the app can
join that PCI address to the motherboard slot designation.

## SCALE command ideas

```text
/usr/sbin/zpool status -gP
/usr/bin/lsblk -o NAME,TYPE,SIZE,MODEL,SERIAL,TRAN,HCTL
/usr/bin/lsscsi -g
```

SCALE and QuantaStor find their SES enclosure devices on every refresh, so the
standing list needs no `sg_ses` lines; the app skips saved per-device ones.

## Generic Linux command ideas

```text
/usr/bin/lsblk -OJ
sudo -n /usr/sbin/mdadm --detail --scan
/usr/sbin/nvme list-subsys -o json
```

## ESXi command ideas

```text
vmware -v
esxcli system version get
esxcli software vib list
esxcli storage core adapter list
esxcli storage core device list
esxcli storage core path list
esxcli storage filesystem list
esxcli storage vmfs extent list
esxcli storage san sas list
/opt/lsi/storcli64/storcli64 /c0 show all J
/opt/lsi/storcli64/storcli64 /c0/vall show all J
/opt/lsi/storcli64/storcli64 /c0/eall/sall show all J
```

Keep these StorCLI lines on ESXi 7 and ESXi 8. ESXi 8 refuses a direct
StorCLI call and installs Broadcom's ESXi 8 package under `/opt/storcli`,
so the app re-runs each read as its `esxcli storcli` equivalent (for
example `esxcli storcli physicaldrive show all --eid=all --id=0 --json
--nolog --sid=all`). It remembers which form the host answered and tries that
one first on the next refresh. If the package list later shows StorCLI is
gone, the app reports it as missing and forgets the remembered form so a
reinstalled package is found again. ESXi 8 adds the `esxcli storcli` commands
only after the host reboots following the install. ESXi 7 support is
best effort.

On validated Broadcom / AVAGO MegaRAID hosts, `lsi_mr3` and
`lsuv2-lsiv2-drivers-plugin` alone are not enough for the richer member-detail
path. If StorCLI is missing, the Admin's `Host Prep / Vendor Tool
Upload` panel is the intended place to stage and install an operator-supplied
Broadcom bundle or VIB. The project does not ship that vendor package itself.

## On-demand commands the app runs separately

These do not have to live in the standing command list:

- `smartctl -x -j`
- `smartctl -x`
- `nvme smart-log -o json`
- `nvme id-ctrl -o json`
- `nvme id-ns -o json`
- LED identify actions such as `sesutil locate` or `sg_ses --set=ident`
- CORE SAS fabric probes such as `mprutil -u N show expanders`

But the SSH user still needs sudo permission for them if the host requires root.

ESXi does not use Linux sudo. Keep that path as direct read-only root or
key-based SSH instead of trying to reuse the CORE/SCALE/Linux sudoers model.
If you do not want to touch the host OS at all, the current Supermicro FatTwin
path can also run as `ipmi` / BMC-only inventory and skip ESXi SSH entirely,
with ESXi added later only as optional enrichment.

## Generated bootstrap permission previews

The blocks below match Admin's default read-only preview. On Linux and
QuantaStor, **Check setup** reports the sudo version and mode. Use the regex
blocks only with sudo 1.9.10 or newer. On older or unknown versions, run
setup to generate exact per-device rules. The preview cannot see the host's
devices. **Re-run setup after adding or replacing disks** or changing device
paths on each affected node. Identify grants use the slot numbers reported by
`sg_ses -p aes`. If no SES slots are found, setup installs read-only access
instead. Exact mode grants SMART only for installed `smartctl` binaries. It
refuses an empty device list or more than 4096 rules.

On Linux and QuantaStor, setup installs the key as the service account. It
can create a missing home or take over a root-owned `.ssh` in a protected
home. In a home the account controls, setup saves root-owned SSH files beside
their replacements and copies readable keys. Admin shows the saved path and
says if it could not copy the keys. Use a real `.ssh` folder and a regular
`authorized_keys` file, not links. The home itself can be a link owned by
root. Minimal hosts need `runuser` or `su`.

On QuantaStor, the SSH reader uses sysfs without sudo to find the physical
`sd` disk under a multipath map. It checks the map WWID against the disk's
SCSI ID or logical unit ID, and uses the first running path in name order
when several exist. An encrypted disk must have exactly one underlying
multipath map. Setup adds no grants for mapper numbers or aliases, so
renumbering a map alone does not require new rules. Rerun setup on each node
after upgrading sudo or changing physical disk paths or `smartctl` locations.

**Remove other sudo grants for this user** accepts single-user identify-light
commands with options such as `--set=ident` or `--set\=ident`. Setup explains
why it left a file for manual review. Unsafe command names are matched to
possible source files, not proven origins: `sudo -l` does not supply filenames.

The single write opt-in adds only identify-light and TrueNAS disk-inventory
commands; upgrading does not change a policy already installed on a host. Do
not split these blocks into partial SMART and SES files or add command
wildcards. Linux and QuantaStor policies must pass `visudo -cf` before installation.

The UI checks the bootstrap result before turning on a bay light over SSH/sudo
or running TrueNAS disk inventory sync. Older
installs, including hand-installed sudo rules, have no verified result. To
enable the controls, rerun service-account bootstrap in Admin with **Allow
identify lights and TrueNAS disk inventory sync** selected, then refresh
inventory. Bootstrap each configured SSH target for the service account.
Changing the SSH user or port requires a matching bootstrap result. This
does not change the UI sign-in policy.
TrueNAS API, UniFi NVR and BMC light controls use their existing backend checks,
not this sudo receipt. If the TrueNAS API attempt fails, switching on the light
via SSH fallback still requires a verified receipt. Turning a light off, including
after a mapping save, does not require the receipt; the target, authorization,
lease and backend checks still apply. Local mappings and aliases need no sudo grants.

Anchored command regexes require sudo 1.9.10 or newer. On older hosts, enumerate
exact per-device commands instead of replacing an argument regex with `*`.
TrueNAS CORE and SCALE store their lists through middleware. Inspect the
`midclt` payload and the installed sudo version there rather than running
`visudo` against it. TrueNAS escapes backslashes while rendering stored command
entries, so the numeric job-poll grant deliberately uses POSIX bracket classes
and contains no backslashes. Copy it exactly.

### TrueNAS CORE

<!-- generated-bootstrap-policy:core:start -->
```text
midclt call user.update USER_ID '{"sudo":true,"sudo_nopasswd":true,"sudo_commands":["/usr/sbin/sesutil map","/usr/sbin/sesutil show","/sbin/camcontrol devlist -v","/usr/local/sbin/smartctl ^-x -j /dev/[A-Za-z0-9_+-][A-Za-z0-9_.+-]*(/[A-Za-z0-9_+-][A-Za-z0-9_.+-]*)?(/[A-Za-z0-9_+-][A-Za-z0-9_.+-]*)?$","/usr/local/sbin/smartctl ^-x /dev/[A-Za-z0-9_+-][A-Za-z0-9_.+-]*(/[A-Za-z0-9_+-][A-Za-z0-9_.+-]*)?(/[A-Za-z0-9_+-][A-Za-z0-9_.+-]*)?$","/usr/sbin/mprutil show adapter","/usr/sbin/mprutil show adapters","/usr/sbin/mprutil show all","/usr/sbin/mprutil show devices","/usr/sbin/mprutil show enclosures","/usr/sbin/mprutil show expanders","/usr/sbin/mprutil show iocfacts","/usr/sbin/mprutil ^-u [0-9]+ show adapter$","/usr/sbin/mprutil ^-u [0-9]+ show all$","/usr/sbin/mprutil ^-u [0-9]+ show devices$","/usr/sbin/mprutil ^-u [0-9]+ show enclosures$","/usr/sbin/mprutil ^-u [0-9]+ show expanders$","/usr/sbin/mprutil ^-u [0-9]+ show iocfacts$","/usr/local/sbin/dmidecode -t slot","/usr/bin/tail -n 4000 /var/log/messages","/sbin/camcontrol ^smpcmd pass[0-9]+ -r 12 40[{][}]11[{][}]06[{][}]02[{][}]00[{][}]00[{][}]00[{][}]00[{][}]00([{][}][0-9a-e][0-9a-f]|[{][}]f[0-9a-e])[{][}]00[{][}]00 -R 28 -$","/usr/local/bin/midclt ^call core[.]get_jobs [[][[]\"id\",\"=\",[0-9]+[]][]]$"]}'
```
<!-- generated-bootstrap-policy:core:end -->

### TrueNAS SCALE

Create a dedicated local user in TrueNAS first, with a home under `/mnt` or
`/home`. Bootstrap looks up its middleware ID with `user.query`. Before it
installs the key, it refuses immutable accounts, UID 950,
`builtin_administrators` membership, an effective `FULL_ADMIN` role (when
`user.query` reports `roles`), primary or auxiliary group sudo grants, users
with password-required sudo commands and users with passwordless commands
outside the app's policy. On SCALE releases whose `user.query` omits `roles`,
only the roles check is skipped and the group and sudo checks still run. An
unreadable `roles` field or unverifiable local group record is refused without
changing the host. Readonly Admin membership is allowed. Bootstrap replaces the
user's **Allowed sudo commands (no password)** list and reads it back before
reporting success.
SCALE regenerates sudoers, so do not install a file in `sudoers.d`.

For manual setup, substitute the middleware ID for `USER_ID`, not the Unix
UID. Pass the commands as shown. TrueNAS escapes them when it renders sudoers.

<!-- generated-bootstrap-policy:scale:start -->
```text
midclt call user.update USER_ID '{"sudo_commands_nopasswd":["/usr/bin/sg_ses ^-p aes /dev/sg[0-9]+$","/usr/bin/sg_ses ^-p ec /dev/sg[0-9]+$","/usr/bin/sg_ses ^--join --filter /dev/sg[0-9]+$","/usr/sbin/smartctl ^-x -j /dev/([A-Za-z0-9_+-]|:)([A-Za-z0-9_.+-]|:)*(/([A-Za-z0-9_+-]|:)([A-Za-z0-9_.+-]|:)*)?(/([A-Za-z0-9_+-]|:)([A-Za-z0-9_.+-]|:)*)?$","/usr/sbin/smartctl ^-x /dev/([A-Za-z0-9_+-]|:)([A-Za-z0-9_.+-]|:)*(/([A-Za-z0-9_+-]|:)([A-Za-z0-9_.+-]|:)*)?(/([A-Za-z0-9_+-]|:)([A-Za-z0-9_.+-]|:)*)?$","/usr/sbin/smartctl ^-d ([A-Za-z0-9])([A-Za-z0-9_+./-]|:)*(,([A-Za-z0-9])([A-Za-z0-9_+./-]|:)*)* -x -j /dev/([A-Za-z0-9_+-]|:)([A-Za-z0-9_.+-]|:)*(/([A-Za-z0-9_+-]|:)([A-Za-z0-9_.+-]|:)*)?(/([A-Za-z0-9_+-]|:)([A-Za-z0-9_.+-]|:)*)?$","/usr/sbin/smartctl ^-d ([A-Za-z0-9])([A-Za-z0-9_+./-]|:)*(,([A-Za-z0-9])([A-Za-z0-9_+./-]|:)*)* -x /dev/([A-Za-z0-9_+-]|:)([A-Za-z0-9_.+-]|:)*(/([A-Za-z0-9_+-]|:)([A-Za-z0-9_.+-]|:)*)?(/([A-Za-z0-9_+-]|:)([A-Za-z0-9_.+-]|:)*)?$","/usr/bin/midclt ^call core[.]get_jobs [[][[]\"id\",\"=\",[0-9]+[]][]]$"]}'
```
<!-- generated-bootstrap-policy:scale:end -->

### Generic Linux

<!-- generated-bootstrap-policy:linux:start -->
```text
# Managed by truenas-jbod-ui admin bootstrap for jbodmap
Defaults:jbodmap !requiretty
Cmnd_Alias JBODMAP_LINUX_CMDS = /usr/sbin/mdadm --detail --scan, \
  /usr/bin/sg_ses ^-p aes /dev/sg[0-9]+$, \
  /usr/bin/sg_ses ^-p ec /dev/sg[0-9]+$, \
  /usr/bin/sg_ses ^--join --filter /dev/sg[0-9]+$, \
  /usr/sbin/smartctl ^-x -j /dev/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*(/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*){0,2}$, \
  /usr/sbin/smartctl ^-x /dev/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*(/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*){0,2}$, \
  /usr/sbin/smartctl ^-d [A-Za-z0-9][A-Za-z0-9_:+./-]*(\,[A-Za-z0-9][A-Za-z0-9_:+./-]*)* -x -j /dev/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*(/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*){0,2}$, \
  /usr/sbin/smartctl ^-d [A-Za-z0-9][A-Za-z0-9_:+./-]*(\,[A-Za-z0-9][A-Za-z0-9_:+./-]*)* -x /dev/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*(/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*){0,2}$, \
  /usr/local/sbin/smartctl ^-x -j /dev/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*(/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*){0,2}$, \
  /usr/local/sbin/smartctl ^-x /dev/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*(/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*){0,2}$, \
  /usr/local/sbin/smartctl ^-d [A-Za-z0-9][A-Za-z0-9_:+./-]*(\,[A-Za-z0-9][A-Za-z0-9_:+./-]*)* -x -j /dev/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*(/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*){0,2}$, \
  /usr/local/sbin/smartctl ^-d [A-Za-z0-9][A-Za-z0-9_:+./-]*(\,[A-Za-z0-9][A-Za-z0-9_:+./-]*)* -x /dev/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*(/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*){0,2}$, \
  /usr/sbin/nvme ^smart-log -o json /dev/nvme[0-9]+$, \
  /usr/sbin/nvme ^id-ctrl -o json /dev/nvme[0-9]+$, \
  /usr/sbin/nvme ^id-ns -o json /dev/nvme[0-9]+n[0-9]+$
jbodmap ALL=(root) NOPASSWD: JBODMAP_LINUX_CMDS
```
<!-- generated-bootstrap-policy:linux:end -->

### QuantaStor

<!-- generated-bootstrap-policy:quantastor:start -->
```text
# Managed by truenas-jbod-ui admin bootstrap for jbodmap
Defaults:jbodmap !requiretty
Cmnd_Alias JBODMAP_QUANTASTOR_CMDS = /usr/bin/sg_ses ^-p aes /dev/sg[0-9]+$, \
  /usr/bin/sg_ses ^-p ec /dev/sg[0-9]+$, \
  /usr/bin/sg_ses ^--join --filter /dev/sg[0-9]+$, \
  /usr/sbin/smartctl ^-x -j /dev/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*(/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*){0,2}$, \
  /usr/sbin/smartctl ^-x /dev/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*(/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*){0,2}$, \
  /usr/sbin/smartctl ^-d [A-Za-z0-9][A-Za-z0-9_:+./-]*(\,[A-Za-z0-9][A-Za-z0-9_:+./-]*)* -x -j /dev/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*(/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*){0,2}$, \
  /usr/sbin/smartctl ^-d [A-Za-z0-9][A-Za-z0-9_:+./-]*(\,[A-Za-z0-9][A-Za-z0-9_:+./-]*)* -x /dev/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*(/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*){0,2}$, \
  /usr/local/sbin/smartctl ^-x -j /dev/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*(/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*){0,2}$, \
  /usr/local/sbin/smartctl ^-x /dev/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*(/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*){0,2}$, \
  /usr/local/sbin/smartctl ^-d [A-Za-z0-9][A-Za-z0-9_:+./-]*(\,[A-Za-z0-9][A-Za-z0-9_:+./-]*)* -x -j /dev/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*(/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*){0,2}$, \
  /usr/local/sbin/smartctl ^-d [A-Za-z0-9][A-Za-z0-9_:+./-]*(\,[A-Za-z0-9][A-Za-z0-9_:+./-]*)* -x /dev/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*(/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*){0,2}$
jbodmap ALL=(root) NOPASSWD: JBODMAP_QUANTASTOR_CMDS
```
<!-- generated-bootstrap-policy:quantastor:end -->

For Linux and QuantaStor with sudo 1.9.10 or newer, save the matching block as one file with
mode `0440`, then run `sudo visudo -cf /etc/sudoers.d/<file>` before moving it
into service. The generated QuantaStor policy contains no `qs` root grant; its
read-only `qs` commands run as the service account with local CLI credentials.

## When to widen permissions

Only widen sudo when a real feature requires it:

- slot correlation is incomplete
- SMART fields are missing
- identify LED control is unavailable
- a Linux host needs controller-native `nvme-cli` data

Do not start with blanket root SSH if command-limited sudo works.
