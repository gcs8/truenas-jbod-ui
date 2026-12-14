# TrueNAS SCALE setup

Start with the middleware websocket API. The app does not use the deprecated
REST `/api/v2.0` path. Add SSH only when you need SES slot mapping, live identify
state, SMART detail, or LED control.

## 1. Connect through the API

Create a read-only or appropriately scoped API key in SCALE. Enter the base
host URL without `/api/v2.0`:

```text
https://scale.example.local
```

An API-only system needs this shape:

```yaml
systems:
  - id: scale-a
    label: SCALE A
    truenas:
      host: https://scale.example.test
      api_key: ""
      platform: scale
      verify_ssl: false
    ssh:
      enabled: false
```

Supply the API key through the setup UI or the documented secret setting. Open
the main UI and confirm that disk and pool inventory loads. Some SCALE systems
do not return usable enclosure rows through middleware. That limitation does
not prevent the API-only inventory from working.

This first connection does not verify the appliance certificate. After the UI
works, [[Advanced Configuration|Advanced-Configuration]] explains how to enable
verification with the system trust store or a private CA bundle.

### Choose the API dialect per host

`api_dialect` selects the middleware wire protocol for one host. The default
`ddp` speaks the legacy `/websocket` endpoint that TrueNAS CORE and every SCALE
release expose. `jsonrpc` speaks the JSON-RPC 2.0 API that SCALE 25.04 and
newer document as the supported interface. Keep CORE hosts on `ddp`; CORE has
no JSON-RPC endpoint. `api_version` is read only by the `jsonrpc` dialect:
`current` follows whatever the appliance serves, and a pinned value such as
`v25.10.0` targets one documented API version.

```yaml
truenas:
  api_dialect: jsonrpc
  api_version: current
```

`max_concurrent_calls` (environment: `TRUENAS_MAX_CONCURRENT_CALLS`) bounds how
many middleware calls the app keeps in flight against one appliance, across
every feature, with either dialect. The SCALE default is 8, under the
middleware's 10-call soft limit; valid values are 1 to 10. The limit is the
total for the whole app: the main UI, history and Admin services each take a
fixed share of it (the default 8 gives the main UI 4, history 2 and Admin 2),
so together they stay within it. A busy reply, or an inventory read that times
out, makes the app back off; the
[[TrueNAS CORE Setup|TrueNAS-CORE-Setup]] page explains both and lists the
share for every value.

The deprecated REST API alert that SCALE 25.10 and newer raise is about
`/api/v2.0`, which this app has never called. It is unrelated to this setting
and to either dialect.

## 2. Add optional SSH enrichment

Use a dedicated `jbodmap` account, SSH key authentication, strict host-key
checking, and command-limited sudo. Replace the example `/dev/sg*` paths with
the SES devices on your host.

```yaml
ssh:
  enabled: true
  host: scale.example.local
  user: jbodmap
  key_path: /run/ssh/id_truenas
  strict_host_key_checking: true
  commands:
    - /usr/sbin/zpool status -gP
    - /usr/bin/lsblk -o NAME,TYPE,SIZE,MODEL,SERIAL,TRAN,HCTL
    - /usr/bin/lsscsi -g
```

Do not add `sg_ses -p aes /dev/sgN` or `-p ec /dev/sgN` lines. The app finds
the enclosure devices itself on every refresh, and `sg` numbers can change after
a reboot or disk change, so a saved line can end up reading a disk instead. The
app skips such lines on SCALE and says so in the refresh warnings.

The app runs `smartctl` on demand for the selected slot, so it does not belong
in the standing command list. The SSH account still needs the bounded sudo
rules for the supported `smartctl` forms.

The app also reads `/sys/class/enclosure` without sudo. Those bindings can map
SATA drives when SES AES pages report one shared SAS address for every bay.

Storage Fabric also discovers SAS transport detail through one fixed
`/usr/bin/python3 -I -c` sysfs survey as the read-only account. It reads
`sas_host`, SCSI host board/firmware, `sas_expander`, `sas_port`, `sas_phy`,
`sas_device` bay/enclosure identifiers and `sas_end_device` block bindings.
It needs no sudo or SMP utilities, installs nothing, and writes nothing. Do not
add Python to sudoers or to the standing SSH commands. Restricted command
gateways must allow only `SAS_TRANSPORT_COMMAND` from
`app/services/linux_sas_transport_read.py`.

Reads are bounded to 4096 rows, 2048 entries per directory, 32768 directory
visits, 512 bytes per attribute, 2 MiB for attribute/output bytes and 10 seconds.
A refused survey keeps the SES-only map and warning; unlinked, `Unknown`,
missing or denied PHY values stay not read rather than zero. Bay identifiers
are retained as reported, never used to guess an offset into the SES bay map.

Create a dedicated local service account in TrueNAS with a home under `/mnt`
or `/home` before running Admin bootstrap. Review the generated SCALE policy
in [[SSH Setup and Sudo|SSH-Setup-and-Sudo]]. Bootstrap replaces the user's
passwordless sudo list through middleware, not a sudoers file. The default
covers SES reads, `/usr/sbin/smartctl` and disk-sync polling. Opt in to write
commands only if you need identify lights or full disk sync.

## 3. Assign enclosure profiles when needed

Pin known enclosure IDs when one SCALE host has several faces:

```yaml
systems:
  - id: offsite-scale
    label: Offsite SCALE
    enclosure_profiles:
      "500304800000b1ff": supermicro-ssg-6048r-front-24
      "500304800000b2ff": supermicro-ssg-6048r-rear-12
    truenas:
      host: https://scale.example.local
      api_key: ""
      platform: scale
      verify_ssl: true
      enclosure_filter: ""
    ssh:
      enabled: true
      host: scale.example.local
      user: jbodmap
      key_path: /run/ssh/id_truenas
      strict_host_key_checking: true
      commands:
        - /usr/sbin/zpool status -gP
        - /usr/bin/lsblk -o NAME,TYPE,SIZE,MODEL,SERIAL,TRAN,HCTL
        - /usr/bin/lsscsi -g
```

A pinned profile preserves the face, tray orientation, and bay labels when
automatic profile matching is not enough. See
[[Profiles and Custom Layouts|Profiles-and-Custom-Layouts]].

If middleware enclosure calls fail, the UI marks that source degraded while
keeping fresh disk and pool data. It retains the last trusted enclosure layout
when one is cached. Advisory non-zero `smartctl` exit codes do not discard valid
command output.
