from __future__ import annotations

import json
import re
import shlex
from contextlib import ExitStack
from pathlib import Path
from typing import Callable

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization

from admin_service.services.linux_account import CREATE, KEY_CHECK, KEY_PREPARE, KEY_RUN, PLANNED_GROUPS, UNDO, setup_notes
from admin_service.services.sudo_sources import EFFECTIVE, SCAN, TRANSACTION, grant_notes, has_grant_warning, has_removable_grants
from app.config import Settings, SSHConfig, _derive_runtime_layout_paths, normalize_text
from app.models.domain import SSHLoginCheckRequest, SystemSetupBootstrapRequest, validate_posix_service_user
from app.services.bootstrap_grants import normalize_ssh_host, recording_bootstrap
from app.services.core_expander_counters import SMP_PHY_ERROR_LOG_SUDO_GRANT
from app.services.ssh_key_manager import SSHKeyManager
from app.services.ssh_probe import (
    HostKeyReview, SSHCommandResult, SSHProbe, redact_ssh_command, ssh_exception_result, ssh_failure_public_summary, ssh_failure_reason,
)


# Parse only the optional leading field, never comments. Preserve restrictions:
# an existing restricted key must not get an unrestricted second entry.
_MERGE_KEYS = r"""
import json, os, re, sys
user, = json.load(sys.stdin)
identifier, username, home, key, policy = sys.argv[1:]
if (str(user["id"]), user["username"], user["home"]) != (identifier, username, home):
    sys.exit(1)
# SCALE 23.10 leaves out a key that is not set. Trust that only without a key file:
# an update replaces every key in it.
if "sshpubkey" not in user:
    try:
        if os.stat(home + "/.ssh/authorized_keys").st_size:
            sys.exit(1)
    except FileNotFoundError:
        pass
existing = user.get("sshpubkey") or ""
kind, blob = key.split()[:2]
pattern = re.compile(r'^[ \t]*(?:(?P<options>(?:[^" \t]|"(?:[^"\\]|\\.)*")+)[ \t]+)?'
                     + re.escape(kind) + r'[ \t]+' + re.escape(blob) + r'(?=[ \t]|$)')
lines, seen = [], set()
for line in existing.rstrip("\n").split("\n") if existing else ():
    line = line.rstrip("\r")
    match = None if line.lstrip().startswith("#") else pattern.match(line)
    if match:
        options = match["options"]
        if options in seen:
            continue
        seen.add(options)
    lines.append(line)
if not seen:
    lines.append(key)
update = json.loads(policy)
# Middleware stores one entry per line; normalize CRLF to LF when merging.
update["sshpubkey"] = "\n".join(lines)
if seen and None not in seen:
    print("restricted:", end="")
print(json.dumps(update, separators=(",", ":")))
"""

_LINUX_KEYS = KEY_PREPARE + r"""
present=$(TNJ_PUBLIC_KEY="$pubkey" awk '
    BEGIN { split(ENVIRON["TNJ_PUBLIC_KEY"], key) }
    /^[ \t]*#/ { next }
    {
        sub(/\r$/, "")
        if ($1 == key[1] && $2 == key[2]) plain=1
        # The options field can contain quoted whitespace and escaped quotes.
        sub(/^[ \t]*/, "")
        if (sub(/^([^" \t]|"([^"\\]|\\.)*")+[ \t]+/, "") && $1 == key[1] && $2 == key[2]) found=1
    }
    END { print (plain ? 1 : found ? 2 : 0) }
' "$authorized_keys_path")
if [ "$present" = 2 ]; then
    echo TNJ_KEY_RESTRICTED=1
elif [ "$present" = 0 ]; then
    key_added=1
    if [ -s "$authorized_keys_path" ] && [ -n "$(tail -c 1 "$authorized_keys_path")" ]; then
        printf '\n' >> "$authorized_keys_path"
    fi
    printf '%s\n' "$pubkey" >> "$authorized_keys_path"
fi
chmod 600 "$authorized_keys_path"
if [ -n "${replace:-}" ]; then
    if [ "$replace" != "$ssh_dir" ]; then chmod 700 "$ssh_dir"; fi
    backup=$replace.before-tnj-$(date +%s)-$$
    if [ "$original" != "$pending" ]; then mv -nT "$replace" "$pending"; [ ! -e "$replace" ]; fi
    mv -nT "$staged" "$replace"; [ ! -e "$staged" ]
    mv -nT "$pending" "$backup" && [ ! -e "$pending" ] || backup=$pending
    echo "TNJ_KEY_SAVED=${backup#"$home_dir/"}"
    authorized_keys_path=$ssh_dir/authorized_keys
fi
if command -v restorecon >/dev/null; then restorecon "$ssh_dir" "$authorized_keys_path" 2>/dev/null || :; fi
trap - EXIT HUP INT TERM PIPE
"""

PUBLIC_KEY_PREFIXES = ("ssh-ed25519 ", "ssh-rsa ", "ecdsa-", "sk-ssh-")
SUDOERS_DIR_CANDIDATES = ("/usr/local/etc/sudoers.d", "/etc/sudoers.d")
SAVED_SUDO_COMMAND_PREFIX = re.compile(r"^sudo\b", re.IGNORECASE)
SAVED_SSH_COMMANDS_UNAVAILABLE_DETAIL = "The saved SSH command list is unavailable."
BOOTSTRAP_SUDO_PASSWORD_UNSUPPORTED_DETAIL = (
    "Bootstrap sends its setup script to the host as command input, so it cannot also "
    "send a sudo password. Log in as root, or as a user with passwordless sudo, and "
    "leave the sudo password blank."
)
CORE_SERVICE_HOME_HELP = (
    "with a home directory under /mnt, shell sh, Disable Password on and this app's "
    "SSH public key pasted in"
)
CORE_SERVICE_HOME_EXAMPLE = "/mnt/tank/home/jbodmap"
CORE_SERVICE_HOME_FIELD_HELP = (
    f"fill in Home directory with a folder on a pool, for example {CORE_SERVICE_HOME_EXAMPLE}, "
    "and setup creates the account"
)
CORE_SERVICE_HOME_INVALID_DETAIL = (
    f"Home directory must be a folder on a pool, for example {CORE_SERVICE_HOME_EXAMPLE}. "
    "Use a path under /mnt/<pool>/ made of letters, digits, '_', '.', '-' and '/' only, "
    "with no '.' or '..' parts."
)
# Only a complete stderr marker can select one of these local messages.
_BOOTSTRAP_REFUSAL_PREFIX = "TNJ_BOOTSTRAP_REFUSAL="
_BOOTSTRAP_REFUSALS = {
    "auth_password_disabled_scale": (
        "Use key login, or in Credentials > Users edit the setup user (including root). Turn on 'SSH Access'. "
        "If 'Disable Password' is checked, clear it and set a password. Then select "
        "'Allow SSH Login with Password (not recommended)'. TrueNAS refuses that option for a user other than root "
        "without a valid home directory and login shell. In System > Services > SSH, enable "
        "'Allow Password Authentication'. Restore temporary settings after setup."
    ),
    "auth_password_disabled_core": (
        "In Services > SSH > Configure, enable 'Allow Password Authentication' and, for root, "
        "'Log in as Root with Password'. Restore the previous settings after setup."
    ),
    "auth_password_disabled_linux": (
        "Check PasswordAuthentication, PermitRootLogin for root and any Match blocks in "
        "/etc/ssh/sshd_config. Reload sshd after changes and restore temporary settings after setup."
    ),
    "auth_publickey_disabled": "SSH does not accept a public key for this login. Check PubkeyAuthentication or use another setup user.",
    "auth_failed_credentials": "SSH rejected the login. Check the setup username and password or key.",
    "host_key_rejected": "Verify the host key fingerprint and update the trusted known_hosts entry before retrying.",
    "sudo_password_required": "The setup user needs passwordless sudo. Log in as root or use an account that can run sudo -n true and sudo -n /bin/sh -s.",
    "preflight_failed": "Could not verify this host. Check the setup user's shell and permissions, then retry.",
    "freebsd_unsupported": "Plain FreeBSD is not supported by Linux setup. For TrueNAS CORE, check the midclt installation.",
    "user_management_unavailable": (
        "The service account doesn't exist and this host has no useradd command to create it. "
        "Install useradd or create the account yourself, then retry."
    ),
    "key_runner": "Cannot install ~/.ssh/authorized_keys as the service account. Install runuser or su and retry.",
    "key_home": "Give the service account access to its home folder (~). If ~ is a link, make sure root owns the link.",
    "key_directory": "Use a real ~/.ssh folder owned by the service account, not a link. Check its permissions and retry.",
    "key_file": "Use a regular ~/.ssh/authorized_keys file owned by the service account, not a link. Then retry.",
    "account_create_failed": (
        "The host could not create the service account. Check that the username and a group with the same name are free, then retry."
    ),
    "service_user_invalid": "Service account username is invalid. Nothing was changed on the host.",
    "scale_midclt_missing": "TrueNAS SCALE midclt was not found. Check Platform and the setup user's PATH for /usr/bin/midclt.",
    "scale_immutable": "This TrueNAS SCALE account is immutable. Use a dedicated service account.",
    "scale_root_uid": "This TrueNAS SCALE account has UID 0, so it is a root account. Use a dedicated service account.",
    "scale_admin_uid": "UID 950 is reserved for the TrueNAS SCALE administrator. Use a dedicated service account.",
    "scale_admin_group": (
        "This user belongs to builtin_administrators. Use a dedicated service account without full admin access."
    ),
    "scale_full_admin": (
        "This user has full admin access (FULL_ADMIN role), usually through builtin_administrators or another group. "
        "Use a dedicated service account without full admin access."
    ),
    "scale_group_sudo": (
        "This user gets sudo grants through one of its local groups. "
        "Use a dedicated service account without group sudo grants."
    ),
    "scale_admin_group_missing": (
        "TrueNAS SCALE middleware did not return the builtin_administrators group, so setup could not verify admin membership. "
        "Nothing was changed on the host."
    ),
    "scale_roles_unverified": (
        "Could not read the service user's roles from TrueNAS SCALE user.query. Nothing was changed on the host."
    ),
    "scale_groups_unverified": (
        "Could not verify builtin_administrators or the service user's local group sudo grants from TrueNAS SCALE middleware. "
        "Nothing was changed on the host."
    ),
    "scale_password_sudo": "This user has password-required sudo commands. Use a dedicated service account.",
    "scale_foreign_sudo": (
        "This user has passwordless sudo commands outside the app's policy. Use a dedicated service account."
    ),
    "scale_update_failed": (
        "TrueNAS SCALE user.update failed. The SSH key may already be installed. Check the user's sudo policy."
    ),
    "scale_account_required": (
        "TrueNAS SCALE requires an existing local service account with a home under /mnt or /home. "
        "Check or create that user in TrueNAS, then run setup again. Nothing was changed on the host."
    ),
    "scale_policy_unverified": (
        "Unable to verify TrueNAS SCALE sudo policy. Check the service user's passwordless sudo commands."
    ),
    "scale_account_unverified": (
        "Could not check the TrueNAS SCALE service account. Verify Credentials > Users and middleware access, then retry."
    ),
    "core_account_unsafe": "Use a dedicated local CORE account without admin groups or password-required sudo. Check Accounts > Users.",
    "core_account_required": (
        "Use a dedicated local CORE service account, not a built-in or directory account. Check Accounts > Users."
    ),
    "core_account_unverified": (
        "Could not check the TrueNAS CORE service account. Verify Accounts > Users and middleware access, then retry."
    ),
    "key_merge_failed": "Unable to read and merge SSH keys for this TrueNAS account. Check the account and retry.",
    "core_update_failed": "TrueNAS CORE user.update failed. Check the user's SSH keys and sudo policy.",
    "core_midclt_missing": "TrueNAS CORE midclt was not found on the remote host. Check Platform and PATH for /usr/local/bin/midclt.",
    "core_home_invalid": f"{CORE_SERVICE_HOME_INVALID_DETAIL} Nothing was changed on the host.",
    "core_uid_unavailable": "TrueNAS CORE user.get_next_uid did not return a safe available UID. Nothing was changed on the host.",
    "core_create_failed": "TrueNAS CORE could not create the service account. Check Accounts > Users and the requested home directory.",
    "core_created_account_missing": (
        "TrueNAS CORE reported creating the service account, but the account was not found afterwards. "
        "Check Accounts > Users, then run this setup again."
    ),
    "core_account_missing": (
        "The TrueNAS CORE service account does not exist. Nothing was changed on the host. "
        f"Fill in Home directory with a folder on a pool, for example {CORE_SERVICE_HOME_EXAMPLE}. "
        f"Or create the account in Accounts > Users {CORE_SERVICE_HOME_HELP}. Then run this setup again."
    ),
    "core_home_outside_mnt": (
        "TrueNAS CORE keeps SSH keys only for accounts whose home directory is under /mnt. "
        f"In Accounts > Users, edit the service account {CORE_SERVICE_HOME_HELP}, then run this setup again."
    ),
    "sudo_visudo_required": "Unable to verify sudo policy: visudo is required. Check the sudo package and root PATH.",
    "sudo_timeout_required": "Unable to verify sudo policy: timeout is required.",
    "sudo_root_unavailable": "Unable to verify sudo policy: root policy is unavailable.",
    "sudo_root_read_failed": "Unable to verify sudo policy: root policy read failed.",
    "sudo_root_too_large": "Unable to verify sudo policy: root policy exceeds 64 KiB.",
    "sudo_include_unsupported": "Unable to verify sudo policy: unsupported include syntax or continued policy lines.",
    "sudo_includedir_missing": (
        "Unable to verify sudo policy: no supported active includedir was found. "
        "Use visudo to check for an active @includedir /etc/sudoers.d or /usr/local/etc/sudoers.d in /etc/sudoers."
    ),
    "sudo_includedir_unwritable": "The active sudo includedir is missing or not writable. Check the directory and root access.",
    "sudo_listing_failed": (
        "Cannot verify the effective sudo permissions. Check sudo -l -U for this user. "
        "Global Defaults requiretty can block even root over SSH without a terminal."
    ),
    "linux_admin": (
        "Use a dedicated account outside admin groups. Setup refuses ALL, directory and wildcard command grants."
    ),
    "sudo_validation_failed": "Unable to verify sudo policy: default policy validation failed or exceeded its bounds.",
    "sudo_root_unsupported": "Unable to verify sudo policy: the default policy root is unsupported.",
    "sudo_rule_limit": "Exact sudo policy exceeds 4096 rules. Upgrade sudo where available (1.9.10 or newer) and rerun setup.",
    "sudo_no_devices": "No supported devices were found for exact sudo rules. Check device access and retry.",
    "sudo_file_type": "Check the truenas-jbod-ui file in sudoers.d. Use a regular file instead of a link or folder.",
    "sudo_fragment_invalid": "Unable to verify sudo policy: the requested fragment failed validation.",
    "sudo_fragment_unconfirmed": (
        "Unable to verify sudo policy: the installed file is not confirmed in the default policy; inspect it manually."
    ),
}
CORE_SERVICE_HOME_SEGMENT = re.compile(r"[A-Za-z0-9_.-]+")
CORE_SERVICE_ACCOUNT_FULL_NAME = "TrueNAS JBOD UI service account"
ESXI_BOOTSTRAP_UNSUPPORTED_DETAIL = (
    "VMware ESXi does not use the Linux one-time bootstrap or sudoers flow. "
    "Save the SSH host, root or key-based auth, and the read-only runtime commands directly instead."
)
IPMI_BOOTSTRAP_UNSUPPORTED_DETAIL = (
    "BMC/IPMI does not support the host service-account bootstrap or sudoers flow. "
    "Configure the BMC account and access permissions directly instead."
)
CORE_MPRUTIL_SUDO_COMMANDS = (
    "/usr/sbin/mprutil show adapter",
    "/usr/sbin/mprutil show adapters",
    "/usr/sbin/mprutil show all",
    "/usr/sbin/mprutil show devices",
    "/usr/sbin/mprutil show enclosures",
    "/usr/sbin/mprutil show expanders",
    "/usr/sbin/mprutil show iocfacts",
    # Anchored, backslash-free EREs (sudo 1.9.10+). A `-u *` glob let sudo
    # match any argument list that ended in `show <page>`.
    "/usr/sbin/mprutil ^-u [0-9]+ show adapter$",
    "/usr/sbin/mprutil ^-u [0-9]+ show all$",
    "/usr/sbin/mprutil ^-u [0-9]+ show devices$",
    "/usr/sbin/mprutil ^-u [0-9]+ show enclosures$",
    "/usr/sbin/mprutil ^-u [0-9]+ show expanders$",
    "/usr/sbin/mprutil ^-u [0-9]+ show iocfacts$",
)
CORE_SESUTIL_LOCATE_SUDO_COMMANDS = (
    "/usr/sbin/sesutil ^locate -u /dev/ses[0-9]+ [0-9]+ on$",
    "/usr/sbin/sesutil ^locate -u /dev/ses[0-9]+ [0-9]+ off$",
)
CORE_DMIDECODE_SUDO_COMMANDS = (
    "/usr/local/sbin/dmidecode -t slot",
)
CORE_MESSAGES_SUDO_COMMANDS = (
    "/usr/bin/tail -n 4000 /var/log/messages",
)
# Expander PHY error counters (#941): one read-only rule for the whole command
# shape, built at run time per pass device and PHY. Discovery reuses the mprutil
# and camcontrol devlist reads above, so no smpphylist grant is needed.
CORE_SMP_PHY_ERROR_LOG_SUDO_COMMANDS = (
    SMP_PHY_ERROR_LOG_SUDO_GRANT,
)
# Device-specific probes the collection path builds at run time from discovered
# devices. They never appear in an operator's saved command list, so the bootstrap
# has to grant them in both the seeded and the supplemental flow (#332, #335).
LINUX_SG_SES_SUDO_COMMANDS = (
    "/usr/bin/sg_ses ^-p aes /dev/sg[0-9]+$",
    "/usr/bin/sg_ses ^-p ec /dev/sg[0-9]+$",
    "/usr/bin/sg_ses ^--join --filter /dev/sg[0-9]+$",
    "/usr/bin/sg_ses ^--dev-slot-num=[0-9]+ --set=ident /dev/sg[0-9]+$",
    "/usr/bin/sg_ses ^--dev-slot-num=[0-9]+ --clear=ident /dev/sg[0-9]+$",
)
SMARTCTL_SUDO_COMMANDS = (
    "/usr/sbin/smartctl ^-x -j /dev/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*(/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*){0,2}$",
    "/usr/sbin/smartctl ^-x /dev/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*(/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*){0,2}$",
    r"/usr/sbin/smartctl ^-d [A-Za-z0-9][A-Za-z0-9_:+./-]*(\,[A-Za-z0-9][A-Za-z0-9_:+./-]*)* -x -j /dev/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*(/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*){0,2}$",
    r"/usr/sbin/smartctl ^-d [A-Za-z0-9][A-Za-z0-9_:+./-]*(\,[A-Za-z0-9][A-Za-z0-9_:+./-]*)* -x /dev/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*(/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*){0,2}$",
    "/usr/local/sbin/smartctl ^-x -j /dev/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*(/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*){0,2}$",
    "/usr/local/sbin/smartctl ^-x /dev/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*(/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*){0,2}$",
    r"/usr/local/sbin/smartctl ^-d [A-Za-z0-9][A-Za-z0-9_:+./-]*(\,[A-Za-z0-9][A-Za-z0-9_:+./-]*)* -x -j /dev/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*(/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*){0,2}$",
    r"/usr/local/sbin/smartctl ^-d [A-Za-z0-9][A-Za-z0-9_:+./-]*(\,[A-Za-z0-9][A-Za-z0-9_:+./-]*)* -x /dev/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*(/[A-Za-z0-9_:+-][A-Za-z0-9_.:+-]*){0,2}$",
)
# TrueNAS CORE stores grants through the middleware, whose sudoers template
# escapes `\`, `,`, `:` and `=` with a backslash. Inside a regex that turns the
# interval `{0,2}` into `{0\,2}`, which matches nothing (#943). These forms use
# two optional path groups instead and keep `:` out of the bracket expressions.
# CORE installs smartctl only under /usr/local/sbin, the middleware refuses a
# grant naming a missing executable, and CORE disks never carry a `-d` type.
CORE_SMARTCTL_DEVICE_PATTERN = (
    "/dev/[A-Za-z0-9_+-][A-Za-z0-9_.+-]*"
    "(/[A-Za-z0-9_+-][A-Za-z0-9_.+-]*)?"
    "(/[A-Za-z0-9_+-][A-Za-z0-9_.+-]*)?"
)
CORE_SMARTCTL_SUDO_COMMANDS = (
    f"/usr/local/sbin/smartctl ^-x -j {CORE_SMARTCTL_DEVICE_PATTERN}$",
    f"/usr/local/sbin/smartctl ^-x {CORE_SMARTCTL_DEVICE_PATTERN}$",
)
# SCALE validates executable paths and escapes commas in sudoers, including
# interval commas. Use the packaged binary, optional groups instead of {0,2},
# and raw separators (the middleware supplies the only escaping layer).
_SCALE_DEVICE_PART = "([A-Za-z0-9_+-]|:)([A-Za-z0-9_.+-]|:)*"
_SCALE_DEVICE = f"/dev/{_SCALE_DEVICE_PART}(/{_SCALE_DEVICE_PART})?(/{_SCALE_DEVICE_PART})?"
_SCALE_TYPE_PART = "([A-Za-z0-9])([A-Za-z0-9_+./-]|:)*"
SCALE_SMARTCTL_SUDO_COMMANDS = tuple(
    f"/usr/sbin/smartctl ^{device_type}-x {output}{_SCALE_DEVICE}$"
    for device_type in ("", f"-d {_SCALE_TYPE_PART}(,{_SCALE_TYPE_PART})* ")
    for output in ("-j ", "")
)
LINUX_NVME_SUDO_COMMANDS = (
    "/usr/sbin/nvme ^smart-log -o json /dev/nvme[0-9]+$",
    "/usr/sbin/nvme ^id-ctrl -o json /dev/nvme[0-9]+$",
    "/usr/sbin/nvme ^id-ns -o json /dev/nvme[0-9]+n[0-9]+$",
)
CORE_MPRUTIL_SHOW_COMMANDS = {
    "adapter",
    "adapters",
    "all",
    "devices",
    "enclosures",
    "expanders",
    "iocfacts",
}
CORE_MPRUTIL_UNIT_SHOW_COMMANDS = CORE_MPRUTIL_SHOW_COMMANDS - {"adapters"}
# TrueNAS middleware calls behind the main UI's disk inventory sync action (#357).
# Backslash-free anchored POSIX EREs survive TrueNAS sudoers rendering and admit
# only the numeric-ID filter built by the poll loop. Sudo globs can otherwise
# consume whitespace and additional arguments.
CORE_MIDCLT_DISK_SYNC_SUDO_COMMANDS = (
    "/usr/local/bin/midclt call disk.multipath_sync",
    "/usr/local/bin/midclt call disk.sync_all",
    r'/usr/local/bin/midclt ^call core[.]get_jobs [[][[]"id","=",[0-9]+[]][]]$',
)
SCALE_MIDCLT_DISK_SYNC_SUDO_COMMANDS = (
    "/usr/bin/midclt call disk.sync_all",
    r'/usr/bin/midclt ^call core[.]get_jobs [[][[]"id","=",[0-9]+[]][]]$',
)
READ_SUDO_COMMANDS_BY_PLATFORM: dict[str, tuple[str, ...]] = {
    "core": (
        "/usr/sbin/sesutil map",
        "/usr/sbin/sesutil show",
        "/sbin/camcontrol devlist -v",
        *CORE_SMARTCTL_SUDO_COMMANDS,
        *CORE_MPRUTIL_SUDO_COMMANDS,
        *CORE_DMIDECODE_SUDO_COMMANDS,
        *CORE_MESSAGES_SUDO_COMMANDS,
        *CORE_SMP_PHY_ERROR_LOG_SUDO_COMMANDS,
        # Polling one numeric job id is read-only even though only the disk-sync
        # action currently consumes it.
        CORE_MIDCLT_DISK_SYNC_SUDO_COMMANDS[2],
    ),
    "scale": (
        *LINUX_SG_SES_SUDO_COMMANDS[:3],
        *SCALE_SMARTCTL_SUDO_COMMANDS,
        SCALE_MIDCLT_DISK_SYNC_SUDO_COMMANDS[1],
    ),
    "linux": (
        "/usr/sbin/mdadm --detail --scan",
        *LINUX_SG_SES_SUDO_COMMANDS[:3],
        *SMARTCTL_SUDO_COMMANDS,
        *LINUX_NVME_SUDO_COMMANDS,
    ),
    "quantastor": (
        *LINUX_SG_SES_SUDO_COMMANDS[:3],
        *SMARTCTL_SUDO_COMMANDS,
    ),
    "esxi": (),
}
WRITE_SUDO_COMMANDS_BY_PLATFORM: dict[str, tuple[str, ...]] = {
    "core": (
        *CORE_SESUTIL_LOCATE_SUDO_COMMANDS,
        *CORE_MIDCLT_DISK_SYNC_SUDO_COMMANDS[:2],
    ),
    "scale": (
        *LINUX_SG_SES_SUDO_COMMANDS[3:],
        SCALE_MIDCLT_DISK_SYNC_SUDO_COMMANDS[0],
    ),
    "linux": LINUX_SG_SES_SUDO_COMMANDS[3:],
    "quantastor": LINUX_SG_SES_SUDO_COMMANDS[3:],
    "esxi": (),
}
SUPPLEMENTAL_READ_SUDO_COMMANDS_BY_PLATFORM: dict[str, tuple[str, ...]] = {
    "core": (
        *CORE_SMARTCTL_SUDO_COMMANDS,
        *CORE_MPRUTIL_SUDO_COMMANDS,
        *CORE_DMIDECODE_SUDO_COMMANDS,
        *CORE_MESSAGES_SUDO_COMMANDS,
        *CORE_SMP_PHY_ERROR_LOG_SUDO_COMMANDS,
        CORE_MIDCLT_DISK_SYNC_SUDO_COMMANDS[2],
    ),
    "scale": (
        *LINUX_SG_SES_SUDO_COMMANDS[:3],
        *SCALE_SMARTCTL_SUDO_COMMANDS,
        SCALE_MIDCLT_DISK_SYNC_SUDO_COMMANDS[1],
    ),
    "linux": (
        *LINUX_SG_SES_SUDO_COMMANDS[:3],
        *SMARTCTL_SUDO_COMMANDS,
        *LINUX_NVME_SUDO_COMMANDS,
    ),
    "quantastor": (
        *LINUX_SG_SES_SUDO_COMMANDS[:3],
        *SMARTCTL_SUDO_COMMANDS,
    ),
    "esxi": (),
}
SUPPLEMENTAL_WRITE_SUDO_COMMANDS_BY_PLATFORM: dict[str, tuple[str, ...]] = {
    platform: commands for platform, commands in WRITE_SUDO_COMMANDS_BY_PLATFORM.items()
}
# Compatibility names now mean the default, read-only policy. Callers that need
# the actuation set must opt in through ``allow_write_commands``.
SUDO_COMMANDS_BY_PLATFORM = READ_SUDO_COMMANDS_BY_PLATFORM
SUPPLEMENTAL_SUDO_COMMANDS_BY_PLATFORM = SUPPLEMENTAL_READ_SUDO_COMMANDS_BY_PLATFORM


# Earlier SSH guide and pre-#943/#1793 bootstrap policies. Recognition only:
# never add these to the commands we install or normalize by executable name.
_LEGACY = {
    "scale": (
        "/usr/bin/sg_ses", "/usr/sbin/smartctl",
        "/usr/bin/sg_ses -p aes /dev/sg*", "/usr/bin/sg_ses -p ec /dev/sg*",
        "/usr/bin/sg_ses --join --filter /dev/sg*",
        "/usr/bin/sg_ses --dev-slot-num=* --set=ident /dev/sg*",
        "/usr/bin/sg_ses --dev-slot-num=* --clear=ident /dev/sg*",
        *(f"/usr/bin/sg_ses {op} /dev/sg{device}" for op in ("-p aes", "-p ec") for device in (27, 38)),
    ),
    "core": ("/usr/local/sbin/smartctl", *(f"/usr/sbin/mprutil -u * show {page}" for page in sorted(CORE_MPRUTIL_UNIT_SHOW_COMMANDS))),
}


def _replaceable(platform: str, install: bool) -> str:
    current = READ_SUDO_COMMANDS_BY_PLATFORM[platform] + WRITE_SUDO_COMMANDS_BY_PLATFORM[platform]
    if not install:
        return json.dumps(current)
    return json.dumps(current
                      + _LEGACY[platform] + SMARTCTL_SUDO_COMMANDS + tuple(
                          f"{binary} {args}" for binary in ("/usr/sbin/smartctl", "/usr/local/sbin/smartctl")
                          for args in ("-x *", "-x -j *", "-d * -x *", "-d * -x -j *")))


_CHECK_COMMANDS = r"""
import re
if not isinstance(commands, list) or not all(isinstance(c, str) for c in commands):
    sys.exit(1)
foreign = set(commands).difference(json.loads(allowed))
if foreign:
    names = set()
    for entry in foreign:
        path = entry.split()[0] if entry.split() else ""
        name = path.rsplit("/", 1)[-1] if path.startswith("/") or path == "ALL" else "other"
        names.add(name if re.fullmatch(r"[A-Za-z0-9_.+-]{1,64}", name) else "other")
    print("TNJ_FOREIGN=" + ",".join(sorted(names)[:16]), file=sys.stderr)
    refuse("scale_foreign_sudo")
"""


def _refusal_detail(platform: str, code: str, stderr: str) -> str:
    detail = _BOOTSTRAP_REFUSALS[code]
    if code == "scale_foreign_sudo":
        match = re.search(r"(?m)^TNJ_FOREIGN=([A-Za-z0-9_.+-]{1,64}(?:,[A-Za-z0-9_.+-]{1,64}){0,15})$", stderr)
        if match:
            detail += f" Offending commands: {match[1]}."
        field = "Accounts > Users > Edit > Sudo Commands" if platform == "core" else (
            "Credentials > Users > Edit > Allowed sudo commands with no password")
        detail += f" For a dedicated account, clear those entries in {field}."
    return detail


def _refusal_command(code: str) -> str:
    """Build a single shell command from static data, including when used after ||."""
    guidance = shlex.quote(_BOOTSTRAP_REFUSALS[code])
    return f"{{ printf '%s\\n' {_BOOTSTRAP_REFUSAL_PREFIX}{code} {guidance} >&2; exit 1; }}"


def _refusal_code(stderr: str) -> str | None:
    for line in stderr.split("\n"):
        if line.startswith(_BOOTSTRAP_REFUSAL_PREFIX):
            code = line.removeprefix(_BOOTSTRAP_REFUSAL_PREFIX).removesuffix("\r")
            if code in _BOOTSTRAP_REFUSALS:
                return code
    return None


def saved_sudo_commands_for_system(settings: Settings, source_system_id: str | None) -> list[str]:
    """Return the saved ``sudo ...`` SSH command lines of a configured system.

    The admin editor hides saved commands behind placeholders, so bootstrap and the
    sudoers preview cannot read them from the request body. They send the saved
    system's id instead and the server resolves the list here, mirroring the
    ``sudo`` prefix filter the editor applies to visible command text. A blank id
    yields an empty list (platform defaults apply); an id that names no configured
    system raises so a stale editor state fails closed instead of silently
    installing the default set.
    """
    normalized_id = normalize_text(source_system_id)
    if not normalized_id:
        return []
    for system in settings.systems:
        if system.id != normalized_id:
            continue
        return [
            str(command).strip()
            for command in system.ssh.commands
            if SAVED_SUDO_COMMAND_PREFIX.match(str(command).strip())
        ]
    raise ValueError(SAVED_SSH_COMMANDS_UNAVAILABLE_DETAIL)


class BootstrapRefused(ValueError):
    def __init__(self, report: dict[str, object]):
        self.report = report
        super().__init__(report["detail"])


_LOGIN_PROBLEMS = {
    "auth_failed": "The host key is trusted, but SSH rejected the login. Check the SSH user and the password or key.",
    "auth_method_disabled": "SSH on this host does not accept this kind of login. Use a key instead of a password, or the other way round.",
    **dict.fromkeys(("key_file_missing", "key_file_unreadable", "key_file_invalid"), "Admin cannot use this SSH key. Choose another key."),
}
_PLATFORM_NAMES = {"core": "TrueNAS CORE", "scale": "TrueNAS SCALE", "linux": "Linux", "quantastor": "QuantaStor"}


class ServiceAccountBootstrapService:
    def __init__(
        self,
        config_path: str,
        *,
        probe_factory: Callable[[SSHConfig], SSHProbe] = SSHProbe,
        known_hosts_path: str | None = None,
    ) -> None:
        self.config_path = config_path
        # The operator's configured trust file (settings.ssh.known_hosts_path);
        # never taken from the request. Falls back to the runtime layout.
        self.known_hosts_path = known_hosts_path or _derive_runtime_layout_paths(config_path)["known_hosts_path"]
        self.key_manager = SSHKeyManager(config_path)
        self.probe_factory = probe_factory

    def trust_host_key(self, host: str, port: int, fingerprint: str, previous: str | None) -> None:
        config = SSHConfig(enabled=True, host=host, port=port, key_path="", commands=[],
                           known_hosts_path=self.known_hosts_path, strict_host_key_checking=True)
        self.probe_factory(config).trust_host_key(fingerprint, previous)

    @staticmethod
    def _host_key_refusal(host: str, port: int, review: HostKeyReview) -> dict[str, object]:
        detail = f"Presented {review.key.get_name()}: {review.key.fingerprint}"
        if review.previous:
            detail = f"Host key changed. Previous: {review.previous.fingerprint}\n" + detail
        detail += "\nVerify the fingerprint through a trusted channel before continuing."
        row = {"host": host, "port": port, "status": "fail", "code": "host_key_rejected",
               "guidance": detail, **review.fingerprints()}
        return {"ok": False, "code": "host_key_rejected", "detail": detail, "results": [row]}

    def check_login(self, payload: SSHLoginCheckRequest) -> dict[str, object]:
        """Sign in and run nothing. An unknown host key ends this before the login is offered."""
        host = normalize_ssh_host(payload.host)
        if not host:
            raise ValueError("Enter a valid SSH host and specify the port separately.")
        config = SSHConfig(enabled=True, host=payload.host, port=payload.port, user=payload.user,
                           key_path=payload.key_path or "", password=payload.password or "", commands=[],
                           known_hosts_path=self.known_hosts_path, strict_host_key_checking=True,
                           timeout_seconds=payload.timeout_seconds)
        code = None
        detail = f"The SSH login works: signed in to {host} as {payload.user}."
        try:
            with self.probe_factory(config).bootstrap_session():
                pass
        except HostKeyReview as review:
            return self._host_key_refusal(host, payload.port, review)
        except Exception as exc:
            code = ssh_failure_reason(ssh_exception_result("login check", exc))
            detail = _LOGIN_PROBLEMS.get(code, "Check the SSH host and port, and that SSH is on.") + f" ({code})"
        row = {"host": host, "port": payload.port, "status": "fail" if code else "pass", "code": code, "guidance": detail}
        return {"ok": not code, "code": code, "detail": detail, "results": [row]}

    def preflight(self, payload: SystemSetupBootstrapRequest) -> dict[str, object]:
        return self._setup(payload, check_only=True)

    def bootstrap_service_account(self, payload: SystemSetupBootstrapRequest) -> dict[str, object]:
        return self._setup(payload, check_only=False)

    def _setup(self, payload: SystemSetupBootstrapRequest, *, check_only: bool) -> dict[str, object]:
        validate_posix_service_user(payload.service_user)
        configured_host = payload.host
        host = normalize_ssh_host(configured_host)
        if not host:
            raise ValueError("Enter a valid SSH host and specify the port separately.")
        payload = payload.model_copy(update={"host": host})
        if payload.platform == "esxi":
            raise ValueError(ESXI_BOOTSTRAP_UNSUPPORTED_DETAIL)
        if payload.platform == "ipmi":
            raise ValueError(IPMI_BOOTSTRAP_UNSUPPORTED_DETAIL)
        if payload.remove_other_sudo_grants and (
            payload.platform not in {"linux", "quantastor"} or not payload.install_sudo_rules
            or payload.service_user in {"root", payload.bootstrap_user}
        ):
            raise ValueError("Only remove grants for a separate Linux or QuantaStor service account when installing sudo rules.")
        if payload.install_sudo_rules:
            # Admit the effective policy before resolving keys or creating a probe.
            self._resolve_sudo_commands(
                payload.platform,
                payload.sudo_commands,
                allow_write_commands=payload.allow_write_commands,
            )
        requires_sudo = self._requires_sudo(payload.bootstrap_user)
        if requires_sudo and payload.bootstrap_sudo_password:
            # The script travels on stdin, which a piped sudo password would share.
            raise ValueError(BOOTSTRAP_SUDO_PASSWORD_UNSUPPORTED_DETAIL)
        self.key_manager.external.check_path(payload.bootstrap_key_path)
        public_key, key_source = self._resolve_public_key(payload)
        fingerprint = self.key_manager.fingerprint(public_key)
        ssh_config = SSHConfig(
            enabled=True,
            host=configured_host,
            port=payload.port,
            user=payload.bootstrap_user,
            key_path=payload.bootstrap_key_path or "",
            password=payload.bootstrap_password or "",
            sudo_password="",
            known_hosts_path=self.known_hosts_path,
            # Runtime TOFU is not consent to send one-time setup credentials.
            strict_host_key_checking=True,
            timeout_seconds=payload.timeout_seconds,
            commands=[],
        )
        with ExitStack() as stack:
            try:
                run = stack.enter_context(self.probe_factory(ssh_config).bootstrap_session())
                result = run("sudo -n true") if requires_sudo else None
                if result is None or result.ok:
                    result = run(self._build_bootstrap_command(payload), stdin_data=self._preflight_script(payload))
                elif result.exit_code is not None and result.exit_code > 0 and not result.local_failure:
                    return self._refused(payload, "sudo_password_required", check_only)
            except HostKeyReview as review:
                refusal = self._host_key_refusal(payload.host, payload.port, review)
                if check_only:
                    return refusal
                raise BootstrapRefused(refusal) from None
            except BootstrapRefused:
                raise
            except Exception as exc:
                result = ssh_exception_result("account preflight", exc)
            report = self._preflight_report(payload, result, check_only, service_key=f"{key_source} ({fingerprint})")
            if check_only:
                return report
            installed = self._install(payload, public_key, key_source, run)
            sudo_warning = installed.pop("sudo_warning")
            if installed.get("key_restricted"):
                return {**installed, "results": [{"host": payload.host, "status": "warn" if installed["ok"] else "fail",
                                                "code": "key_restricted", "guidance": installed["detail"]}]}
            if not installed["ok"] or (payload.install_sudo_rules and payload.platform in {"linux", "quantastor"}):
                # The check described the previous policy. Show the final state instead.
                results = report.get("results")
                if isinstance(results, list) and results:
                    status = "fail" if not installed["ok"] else "warn" if sudo_warning else "pass"
                    results[0].update(status=status, guidance=installed["detail"])
            return {**installed, "results": report["results"]}

    def _preflight_script(self, payload: SystemSetupBootstrapRequest) -> str:
        user = validate_posix_service_user(payload.service_user)
        # Derive the platform independently of the selection. SCALE is found
        # through midclt; /etc/version only matches text naming TrueNAS so
        # bare release numbers on Linux hosts still pass as Linux.
        lines = [
            'kernel=$(uname -s)',
            'midclt_path=$(command -v midclt || true)',
            'version=',
            'if [ -r /etc/version ]; then read -r version < /etc/version || :; fi',
            'case "$kernel" in',
            '  FreeBSD)',
            '    if [ -n "$midclt_path" ] || [ -x /usr/local/bin/midclt ] || [ "${version#TrueNAS}" != "$version" ]; then os=core',
            f'    else {_refusal_command("freebsd_unsupported")}; fi ;;',
            '  Linux)',
            '    if [ -n "$midclt_path" ] || [ -x /usr/bin/midclt ] || [ -x /usr/local/bin/midclt ] ||',
            '       [ "${version#TrueNAS}" != "$version" ]; then os=scale',
            '    elif command -v qs >/dev/null 2>&1 || [ -x /usr/bin/qs ]; then os=quantastor',
            '    else os=linux; fi ;;',
            '  *) exit 1 ;;',
            'esac',
            f'[ "$os" = {shlex.quote(payload.platform)} ] || {{ echo "TNJ_MISMATCH=$os"; exit 1; }}',
            'account=present',
        ]
        if payload.platform == "scale":
            lines.extend(self._scale_account_lookup_script(user, payload.install_sudo_rules))
        elif payload.platform == "core":
            try:
                missing = "account=create" if self._core_service_home(payload) else _refusal_command("core_account_missing")
            except ValueError:
                missing = _refusal_command("core_home_invalid")
            query = json.dumps([["username", "=", user]], separators=(",", ":"))
            lines.extend([
                f'[ -n "$midclt_path" ] || {_refusal_command("core_midclt_missing")}',
                f'svc_query={shlex.quote(query)}',
                *self._core_account_query_lines(payload.install_sudo_rules),
                'pool_root=/mnt',
                f'if [ -z "$svc_id" ]; then {missing}',
                f'else case "$home_dir" in "$pool_root"/?*) ;; *) {_refusal_command("core_home_outside_mnt")} ;; esac; fi',
            ])
        else:
            lines.extend([
                'id -u "$svc_user" >/dev/null 2>&1 || account=create',
                '[ "$account" = present ] || command -v pw >/dev/null 2>&1 || command -v useradd >/dev/null 2>&1 || '
                + _refusal_command("user_management_unavailable"),
                PLANNED_GROUPS,
            ])
            if payload.install_sudo_rules:
                lines.extend(self._linux_sudo_checks())
            else:
                lines.extend(["sudoers_dir=", *self._linux_sudo_mode_probe()])
            lines.extend([
                f'sudoers_path="$sudoers_dir/{self._sudoers_filename(user)}"',
                'policy_check=$(mktemp)',
                "trap 'rm -f \"$policy_check\"' EXIT",
                'remove_other=0', SCAN,
                'if ! command -v visudo >/dev/null && ! command -v sudo >/dev/null; then scan_grants;',
                'elif (ulimit -f 128 && timeout 10 visudo -c > "$policy_check" 2>&1); then scan_grants;',
                f'else {_refusal_command("sudo_validation_failed")}; fi',
                'if [ "${account:-present}" = present ]; then echo "TNJ_EFFECTIVE=$effective"; fi',
            ])
            if payload.install_sudo_rules:
                lines.append('echo "TNJ_SUDO=$sudo_version:$sudo_mode"')
                # Setup uses mkdir -p. Check the nearest existing ancestor
                # without creating anything or following a dangling link.
                lines.extend([
                    'dir=$sudoers_dir',
                    'while [ ! -e "$dir" ] && [ ! -L "$dir" ]; do dir=${dir%/*}; dir=${dir:-/}; done',
                    f'[ -d "$dir" ] && [ -w "$dir" ] && [ -x "$dir" ] || {_refusal_command("sudo_includedir_unwritable")}',
                    # Build the same rules as setup and drop them. Without writes this sends nothing to a shelf.
                    'if [ "$sudo_mode" = exact ]; then (',
                    self._exact_sudo_script(user, payload.platform, mdadm=payload.platform == "linux", writes=False),
                    ') >/dev/null; fi',
                ])
        if payload.platform in {"core", "scale"}:
            # Merge a stand-in key and drop the result. Setup would refuse the same unreadable reply.
            lines.extend(['if [ -n "$svc_id" ]; then', "pubkey='ssh-ed25519 check'", "midclt_payload={}", *self._merge_key_lines(), "fi"])
        return "\n".join([
            "set -eu", f"svc_user={shlex.quote(user)}", "check_host() {", *lines,
            'echo "TNJ_ACCOUNT=$account"',
            *([KEY_RUN, 'if [ "$account" = present ]; then key_step check ' + shlex.quote(KEY_CHECK) + '; fi']
              if payload.platform in {"linux", "quantastor"} else []),
            "}", "check_host </dev/null", "",
        ])

    @staticmethod
    def _refused(
        payload: SystemSetupBootstrapRequest, code: str, check_only: bool, detail: str | None = None,
    ) -> dict[str, object]:
        detail = detail or _BOOTSTRAP_REFUSALS[code]
        row = {"host": payload.host, "status": "fail", "code": code, "guidance": detail}
        report = {"ok": False, "code": code, "detail": detail, "results": [row]}
        if not check_only:
            raise BootstrapRefused(report)
        return report

    def _preflight_report(
        self, payload: SystemSetupBootstrapRequest, result: SSHCommandResult, check_only: bool,
        *, service_key: str = "",
    ) -> dict[str, object]:
        platform = payload.platform
        family = platform if platform in {"scale", "core"} else "linux"
        password_code = f"auth_password_disabled_{family}"
        if result.local_failure:
            code = ssh_failure_reason(result)
            if code == "auth_method_disabled":
                code = "auth_publickey_disabled" if payload.bootstrap_key_path else password_code
            if code == "auth_failed":
                code = "auth_failed_credentials"
                detail = _BOOTSTRAP_REFUSALS[code]
                if payload.bootstrap_user == "root" and payload.bootstrap_password:
                    detail += " " + _BOOTSTRAP_REFUSALS[password_code]
                return self._refused(payload, code, check_only, detail)
            detail = _BOOTSTRAP_REFUSALS.get(code) or ssh_failure_public_summary(result, explain_local=True)
            return self._refused(payload, code, check_only, detail)

        # Only fixed markers can select local copy. Never reflect remote text.
        markers = result.stdout.splitlines()
        detected = [name for name in _PLATFORM_NAMES if f"TNJ_MISMATCH={name}" in markers]
        if len(detected) == 1 and detected[0] != platform:
            name = _PLATFORM_NAMES[detected[0]]
            detail = f"This host looks like {name}. Switch Platform to {name} and retry."
            return self._refused(payload, "platform_mismatch", check_only, detail)
        if not result.ok:
            if result.exit_code is None or result.exit_code <= 0:
                detail = "SSH returned no exit status. Check the connection and retry."
                return self._refused(payload, "ssh_transport_failed", check_only, detail)
            code = _refusal_code(result.stderr)
            if not code and self._requires_sudo(payload.bootstrap_user) and ssh_failure_reason(result) == "sudo_password_required":
                code = "sudo_password_required"
            code = code or "preflight_failed"
            detail = _refusal_detail(platform, code, result.stderr)
            if code in {
                "scale_admin_group", "scale_full_admin", "scale_group_sudo", "scale_root_uid", "scale_admin_uid",
                "scale_password_sudo", "scale_foreign_sudo", "core_account_unsafe", "linux_admin",
            }:
                detail += (
                    " This account has more permissions than expected. Saved write permissions were not changed. "
                    "Remove the extra permissions on the host or switch to a dedicated service account, "
                    "then run Check setup and Set up the user in Admin."
                )
            if code == "linux_admin":
                if new := re.search(r"(?m)^TNJ_NEW_ADMIN=(sudo|wheel|admin|rule)$", result.stdout):
                    detail = (
                        f"A new account named {payload.service_user} would get admin rights on this host from "
                        f"{'an existing sudo rule' if new[1] == 'rule' else f'the group {new[1]}'}. Nothing was changed on the host. "
                        "Change that rule or group, or create a limited account yourself, then run Check setup again."
                    )
                detail += grant_notes(result.stdout)
            return self._refused(payload, code, check_only, detail)
        create = "TNJ_ACCOUNT=create" in markers
        if detected or create == ("TNJ_ACCOUNT=present" in markers):
            return self._refused(payload, "preflight_failed", check_only)
        sudo_path = "middleware" if family != "linux" else "includedir"
        if not payload.install_sudo_rules:
            sudo_path = "skipped"
        detail = "\n".join([
            "Pass: SSH login", f"Pass: {_PLATFORM_NAMES[platform]}",
            "Warn: setup will create the service account" if create else "Pass: service account found",
            {"middleware": "Pass: sudo through TrueNAS middleware", "includedir": "Pass: sudo includedir writable or creatable",
             "skipped": "Sudo rules: not requested"}[sudo_path],
        ])
        if check_only and "TNJ_KEY_HOME" in markers:
            detail += "\nSetup will create any missing home folders and give the service account its .ssh folder."
        if check_only and "TNJ_KEY_COPY" in markers:
            detail += "\nSetup will save the root-owned SSH folder or key file beside its replacement and copy readable keys."
        if check_only and service_key:
            detail = f"Service key: {service_key}\n{detail}"
        row: dict[str, object] = {
            "host": payload.host, "status": "warn" if create else "pass", "guidance": detail,
            "platform": platform, "service_user_exists": not create, "sudo_path": sudo_path,
        }
        if sudo_path == "includedir":
            # Admit only a bounded version token and a fixed mode, never the banner.
            marker = next((line for line in markers if line.startswith("TNJ_SUDO=")), "")
            match = re.fullmatch(
                r"TNJ_SUDO=([0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}(?:p[0-9]{1,4})?):(regex|exact)", marker,
            )
            version, mode = match.groups() if match else ("unknown", "exact")
            description = ("regex rules" if mode == "regex" else
                           "exact per-device rules; re-run setup after adding or replacing disks or changing physical paths")
            detail += f"\nSudo {version}: {description}."
            row.update(sudo_version=version, sudo_mode=mode, guidance=detail)
        if family == "linux" and (notes := grant_notes(result.stdout)):
            detail += notes
            row["guidance"] = detail
            if check_only and payload.install_sudo_rules and payload.service_user not in {"root", payload.bootstrap_user}:
                row["removable_grants"] = has_removable_grants(result.stdout)
            if has_grant_warning(result.stdout):
                row["status"] = "warn"
        return {"ok": True, "detail": detail, "results": [row]}

    def _install(
        self, payload: SystemSetupBootstrapRequest, public_key: str, key_source: str, run: Callable[..., SSHCommandResult],
    ) -> dict[str, object]:
        command = self._build_bootstrap_command(payload)
        script = self._build_remote_script(payload, public_key) + "\n"
        with recording_bootstrap(self.config_path, payload.host, payload.port, payload.service_user, payload.platform) as record:
            try:
                result = run(command, stdin_data=script)
            except Exception as exc:
                result = ssh_exception_result("account setup", exc)
            if not result.ok:
                code = None
                if result.local_failure is None and result.exit_code is not None and result.exit_code > 0:
                    code = _refusal_code(result.stderr)
                notes = setup_notes(result.stdout, payload.platform, payload.service_user,
                                    refused=code is not None, home=payload.service_home)
                if code:
                    raise ValueError(_refusal_detail(payload.platform, code, result.stderr) + notes)
                raise ValueError(f"SSH account setup failed: {ssh_failure_public_summary(result, explain_local=True)}{notes}")
            details = self._parse_output(result.stdout)
            policy = details.get("sudo_rules_installed")
            no_slots = (policy == "read_no_slots" and payload.platform in {"linux", "quantastor"}
                        and payload.install_sudo_rules and payload.allow_write_commands)
            sudo_verified = (policy == "1" or no_slots) and details.get("service_user") == payload.service_user
            writes_installed = payload.install_sudo_rules and sudo_verified and payload.allow_write_commands and not no_slots
            if payload.install_sudo_rules and sudo_verified:
                record(writes_installed)
        policy_unverified = payload.install_sudo_rules and not sudo_verified
        account_created = details.get("account_created") == "1"
        restricted = "TNJ_KEY_RESTRICTED=1" in result.stdout.splitlines()
        unread = re.findall(r"(?m)^TNJ_SHELF_UNREAD=(/dev/sg[0-9]{1,9})$", result.stdout)
        provisioned = (
            f"Created {payload.service_user} on {payload.host} through the TrueNAS middleware"
            if account_created and payload.platform == "core"
            else f"Provisioned {payload.service_user} on {payload.host}"
        )
        if policy_unverified:
            detail = "The requested sudo policy installation could not be verified. Account setup may have completed."
        else:
            detail = (f"{provisioned} using one-time setup credentials. "
                      "Those bootstrap credentials were used only for this action and were not written to config.yaml.")
            if no_slots:
                detail += " Installed read-only permissions. Identify lights are unavailable: no SES slots found."
            if unread:
                more = f" and {len(unread) - 8} more" if len(unread) > 8 else ""
                detail += (f"\nWarning: {', '.join(unread[:8])}{more} did not answer in time, so identify lights are not allowed there. "
                           "Check that shelf, then run setup again.")
            if payload.platform in {"linux", "quantastor"}:
                detail += grant_notes(result.stdout, after_setup=True)
        saved = re.search(r"(?m)^TNJ_KEY_SAVED=(\.ssh(?:/authorized_keys)?\.before-tnj-(?:\d{1,12}-\d{1,10}|pending))$", result.stdout)
        if saved:
            detail += f"\nSaved the original at ~/{saved[1]}."
            if "TNJ_KEY_UNREADABLE" in result.stdout.splitlines():
                detail += " The service account could not read the old keys, so setup did not copy them. "\
                          "They did not work for SSH either. If they limited this app's key, for example with from=, add that again."
        if restricted:
            detail += (
                "\nWarning: service login may be restricted by existing SSH key options. "
                "No unrestricted copy was added. Verify the restrictions or choose a different service key and run setup again."
            )
        return {
            "ok": not policy_unverified,
            "sudo_warning": no_slots or bool(unread) or has_grant_warning(result.stdout),
            "key_restricted": restricted,
            "host": payload.host,
            "platform": payload.platform,
            "bootstrap_user": payload.bootstrap_user,
            "service_user": details.get("service_user") or payload.service_user,
            "service_home": details.get("service_home"),
            "authorized_keys_path": details.get("authorized_keys_path"),
            "sudo_rules_installed": payload.install_sudo_rules and sudo_verified,
            "write_rules_installed": writes_installed,
            "write_unavailable_reason": "no_ses_slots" if no_slots and sudo_verified else None,
            "account_created": account_created,
            "sudoers_path": details.get("sudoers_path"),
            "permission_target": details.get("permission_target") or details.get("sudoers_path"),
            "key_source": key_source,
            "detail": detail,
        }

    def _check_manual_key_path(self, path: str | None) -> None:
        if path:
            key_path = Path(path)
            self.key_manager.external.check_path(str(key_path))
            self.key_manager.external.check_path(f"{key_path}.pub")

    def _resolve_public_key(self, payload: SystemSetupBootstrapRequest) -> tuple[str, str]:
        if payload.service_key_source == "external":
            return self.key_manager.external.resolve(payload.service_key_name, payload.service_public_key)
        if payload.service_key_name:
            for key in self.key_manager.list_keys():
                if key.get("source") == "external":
                    continue
                if key.get("name") == payload.service_key_name and key.get("public_key"):
                    return str(key["public_key"]).strip(), f"managed key {payload.service_key_name}"
            raise ValueError("Managed SSH key unavailable. Refresh SSH Key Source and choose a key.")

        if payload.service_key_path:
            self._check_manual_key_path(payload.service_key_path)
            key_path = Path(payload.service_key_path)
            if not key_path.exists():
                raise ValueError(f"SSH key file '{payload.service_key_path}' was not found in the admin container.")
            public_path = Path(f"{key_path}.pub")
            if public_path.exists():
                content = self.key_manager.external.read_manual(public_path)
                return self._load_public_key_text(content.decode("utf-8")), str(public_path)
            content = self.key_manager.external.read_manual(key_path)
            return self._derive_public_key_from_private_key(content), str(key_path)

        if payload.service_public_key:
            return self._load_public_key_text(payload.service_public_key), "inline public key"

        raise ValueError("No usable SSH key could be resolved for bootstrap.")

    @staticmethod
    def _load_public_key_text(content: str) -> str:
        for line in str(content).splitlines():
            stripped = line.strip()
            if stripped.startswith(PUBLIC_KEY_PREFIXES):
                try:
                    serialization.load_ssh_public_key(stripped.encode("utf-8"))
                except (ValueError, UnsupportedAlgorithm):
                    break
                return stripped
        raise ValueError("The provided SSH public key text is not in a supported OpenSSH format.")

    @classmethod
    def _derive_public_key_from_private_key(cls, payload: bytes) -> str:
        for loader in (
            serialization.load_ssh_private_key,
            serialization.load_pem_private_key,
        ):
            try:
                private_key = loader(payload, password=None)
                return private_key.public_key().public_bytes(
                    encoding=serialization.Encoding.OpenSSH,
                    format=serialization.PublicFormat.OpenSSH,
                ).decode("ascii")
            except (TypeError, ValueError):
                continue
        raise ValueError("The selected SSH key path does not contain a supported private key.")

    @staticmethod
    def _core_service_home(payload: SystemSetupBootstrapRequest) -> str | None:
        """Return the validated CORE home for a new account, or None when unset.

        The middleware only keeps SSH keys for homes under /mnt and refuses a
        home that is not on a pool. Bootstrap also refuses the pool root itself
        and anything outside a conservative character set, so the value is safe
        to hand to `user.create` (#947). Other platforms ignore the field.
        """
        if payload.platform != "core":
            return None
        home = normalize_text(payload.service_home)
        if not home:
            return None
        if home.endswith("/"):
            home = home[:-1]
        if not home.startswith("/mnt/"):
            raise ValueError(CORE_SERVICE_HOME_INVALID_DETAIL)
        segments = home[len("/mnt/"):].split("/")
        if len(segments) < 2:
            raise ValueError(CORE_SERVICE_HOME_INVALID_DETAIL)
        for segment in segments:
            if segment in {".", ".."} or not CORE_SERVICE_HOME_SEGMENT.fullmatch(segment):
                raise ValueError(CORE_SERVICE_HOME_INVALID_DETAIL)
        return home

    def _build_bootstrap_command(self, payload: SystemSetupBootstrapRequest) -> str:
        # sshd hands this string to the login user's shell, which is csh for root
        # on TrueNAS CORE. Keep it one line with no quoting; the script itself
        # goes on stdin. FreeBSD's /bin/sh has no -l option (#947).
        if self._requires_sudo(payload.bootstrap_user):
            return "sudo -n /bin/sh -s"
        return "/bin/sh -s"

    @staticmethod
    def _requires_sudo(bootstrap_user: str) -> bool:
        normalized = str(bootstrap_user or "").strip().lower()
        return normalized not in {"root", "toor"}

    def _build_remote_script(self, payload: SystemSetupBootstrapRequest, public_key: str) -> str:
        service_user = validate_posix_service_user(payload.service_user)
        service_shell = payload.service_shell
        install_sudo = "1" if payload.install_sudo_rules else "0"
        middleware = payload.platform in {"core", "scale"}
        build_policy = (
            self._build_scale_midclt_user_update_payload
            if payload.platform == "scale" else self._build_core_midclt_user_update_payload
        )
        midclt_payload = (
            build_policy(
                payload.sudo_commands,
                allow_write_commands=payload.allow_write_commands,
            )
            if payload.install_sudo_rules and middleware
            else ""
        )
        if payload.platform == "core":
            invalid_home = False
            try:
                service_home = self._core_service_home(payload)
            except ValueError:
                # Existence is only known after the remote read-only lookup.
                # Never send an invalid home; reject it only if creation is needed.
                service_home = None
                invalid_home = True
            account_lines = self._core_account_lookup_script(
                self._build_core_midclt_user_create_payload(
                    service_user, service_shell, service_home, public_key
                )
                if service_home
                else None,
                install=payload.install_sudo_rules,
                invalid_home=invalid_home,
                service_user=service_user,
            )
        elif payload.platform == "scale":
            account_lines = self._scale_account_lookup_script(service_user, payload.install_sudo_rules)
        else:
            account_lines = [
                UNDO, CREATE,
                "trap undo_setup EXIT",
                "trap 'exit 1' HUP INT TERM PIPE",
                "account_created=1",
                "if id -u \"$svc_user\" >/dev/null 2>&1; then",
                "  account_created=0",
                "elif command -v pw >/dev/null 2>&1; then",
                "  account_made=maybe",
                "  pw useradd \"$svc_user\" -m -s \"$svc_shell\"",
                "elif command -v useradd >/dev/null 2>&1; then",
                f"  create_account || {_refusal_command('account_create_failed')}",
                "else",
                f"  {_refusal_command('user_management_unavailable')}",
                "fi",
                # A newly created account can now inherit effective grants. Never
                # install its key before sudo has evaluated the actual identity.
                'export LC_ALL=C; sudo_mode=exact', EFFECTIVE,
                'effective_grants; require_dedicated',
                KEY_RUN,
            ]
        script_lines = [
            *account_lines,
            "ssh_dir=\"$home_dir/.ssh\"",
            "authorized_keys_path=\"$ssh_dir/authorized_keys\"",
            "sudoers_path=",
            "permission_target=",
        ]
        if middleware:
            script_lines.extend([
                f"midclt_payload={shlex.quote(midclt_payload or '{}')}",
                *self._merge_key_lines(),
                'case "$midclt_payload" in restricted:*) echo TNJ_KEY_RESTRICTED=1; midclt_payload=${midclt_payload#restricted:} ;; esac',
                'midclt call user.update "$svc_id" "$midclt_payload" >/dev/null 2>&1 || '
                + _refusal_command(f"{payload.platform}_update_failed"),
                *([f"echo TNJ_LEFT={'saved' if payload.install_sudo_rules else 'saved_key'}"] if payload.platform == "scale" else []),
            ])
        else:
            # Last of all: a setup that stops earlier never leaves a key behind.
            script_lines.extend([
                "install_key() {",
                "  key_step install " + shlex.quote(KEY_CHECK + _LINUX_KEYS),
                "}",
            ])
        script_lines.append('if [ "$install_sudo" = "1" ]; then')
        if middleware:
            script_lines.extend([
                '  sudoers_path="midclt:user.update:$svc_id"',
                '  permission_target="$sudoers_path"',
            ])
            if payload.platform == "scale":
                script_lines.extend([
                    '  if ! installed=$(scale_account "$midclt_payload"); then',
                    # The key and the sudo list are saved by now. Show the check's own reason,
                    # but none that says that nothing was changed.
                    "    case \"$installed\" in scale_admin_group|scale_full_admin|scale_group_sudo|scale_root_uid|scale_admin_uid|scale_immutable|"
                    "scale_password_sudo|scale_foreign_sudo) ;; *) installed= ;; esac",
                    f'    printf \'{_BOOTSTRAP_REFUSAL_PREFIX}%s\\n\' "${{installed:-scale_policy_unverified}}" >&2',
                    "    exit 1",
                    "  fi",
                    f'  [ "$installed" = "$svc_account" ] || {_refusal_command("scale_policy_unverified")}',
                ])
        elif payload.install_sudo_rules:
            commands = self._resolve_sudo_commands(
                payload.platform, payload.sudo_commands, allow_write_commands=payload.allow_write_commands,
            )
            script_lines.extend(self._linux_sudo_policy_script(
                service_user, payload.platform, commands, remove=payload.remove_other_sudo_grants,
            ).splitlines())
        else:
            script_lines.extend(["  :", "else", "  install_key", "  trap - EXIT HUP INT TERM PIPE"])
        script_lines.extend(
            [
            "fi",
            "printf 'BOOTSTRAP_SERVICE_USER=%s\\n' \"$svc_user\"",
            "printf 'BOOTSTRAP_SERVICE_HOME=%s\\n' \"$home_dir\"",
            "printf 'BOOTSTRAP_AUTHORIZED_KEYS_PATH=%s\\n' \"$authorized_keys_path\"",
            "printf 'BOOTSTRAP_SUDOERS_PATH=%s\\n' \"$sudoers_path\"",
            "printf 'BOOTSTRAP_PERMISSION_TARGET=%s\\n' \"$permission_target\"",
            "printf 'BOOTSTRAP_SUDO_RULES_INSTALLED=%s\\n' \"$install_sudo\"",
            ]
        )
        if payload.platform != "scale":
            script_lines.append("printf 'BOOTSTRAP_ACCOUNT_CREATED=%s\\n' \"$account_created\"")
        # `/bin/sh -s` reads this script from stdin. The shell parses the whole
        # function before running it, and the body's own stdin is /dev/null, so
        # no command it runs can read the rest of the script as its input.
        return "\n".join(
            [
                "set -eu",
                f"svc_user={shlex.quote(service_user)}",
                f"svc_shell={shlex.quote(service_shell)}",
                f"pubkey={shlex.quote(public_key)}",
                f"install_sudo={shlex.quote(install_sudo)}",
                "bootstrap_main() {",
                *script_lines,
                "}",
                "bootstrap_main </dev/null",
            ]
        )

    @staticmethod
    def _merge_key_lines() -> list[str]:
        select = json.dumps({"select": ["id", "username", "home", "sshpubkey"]}, separators=(",", ":"))
        return [
            f'rows=$(midclt call user.query "$svc_query" {shlex.quote(select)}) || {_refusal_command("key_merge_failed")}',
            f'midclt_payload=$(printf \'%s\\n\' "$rows" | python3 -I -c {shlex.quote(_MERGE_KEYS)} '
            f'"$svc_id" "$svc_user" "$home_dir" "$pubkey" "$midclt_payload") || {_refusal_command("key_merge_failed")}',
        ]

    @staticmethod
    def _scale_account_lookup_script(service_user: str, install: bool) -> list[str]:
        # SCALE ships Python with middleware. Decode the selected fields as JSON:
        # command regexes contain punctuation and escaped quotes, not shell text.
        query = json.dumps([["username", "=", service_user], ["local", "=", True]], separators=(",", ":"))
        fields = [
            "id", "uid", "username", "local", "builtin", "immutable", "home", "group", "groups", "roles",
            "sudo_commands", "sudo_commands_nopasswd",
        ]
        # Recognize our previous write grants even when downgrading to read-only.
        allowed = _replaceable("scale", install)
        options = json.dumps({"select": fields}, separators=(",", ":"))
        parse_account = r"""
import json, subprocess, sys
username, expected, allowed = sys.argv[1:]

def refuse(code):
    print(code)
    sys.exit(1)

rows = json.load(sys.stdin)
if not isinstance(rows, list):
    sys.exit(1)
if rows == []:
    refuse("scale_account_required")
if len(rows) != 1 or not isinstance(rows[0], dict):
    sys.exit(1)
user = rows[0]
if user["username"] != username or type(user["local"]) is not bool or type(user["builtin"]) is not bool:
    sys.exit(1)
if user["local"] is not True or user["builtin"] is not False:
    refuse("scale_account_required")
identifier, home = user["id"], user["home"]
if type(identifier) is not int or identifier <= 0 or not isinstance(home, str) or not home.isprintable() or ":" in home:
    sys.exit(1)
if not home.startswith(("/mnt/", "/home/")):
    refuse("scale_account_required")
if any(part in ("", ".", "..") for part in home.split("/")[2:]):
    sys.exit(1)
if type(user["immutable"]) is not bool:
    sys.exit(1)
if user["immutable"]:
    refuse("scale_immutable")
if type(user["uid"]) is not int or user["uid"] < 0:
    sys.exit(1)
if user["uid"] == 0:
    refuse("scale_root_uid")
if user["uid"] == 950:
    refuse("scale_admin_uid")
if "roles" in user:
    roles = user["roles"]
    if not isinstance(roles, list) or not all(isinstance(role, str) for role in roles):
        refuse("scale_roles_unverified")
    if "FULL_ADMIN" in roles:
        refuse("scale_full_admin")
# SCALE membership uses middleware IDs, not Unix GIDs. Request only these
# groups and the built-in admin group, never the full directory or its grants.
try:
    groups = user["groups"] + [user["group"]["id"]]
except (KeyError, TypeError):
    refuse("scale_groups_unverified")
if not all(type(group) is int and group > 0 for group in groups):
    refuse("scale_groups_unverified")
filters = [["local", "=", True], ["OR", [["name", "=", "builtin_administrators"], ["id", "in", groups]]]]
options = {"select": ["id", "name", "sudo_commands", "sudo_commands_nopasswd"]}
try:
    rows = json.loads(subprocess.check_output(["midclt", "call", "group.query", json.dumps(filters), json.dumps(options)]))
    if not isinstance(rows, list):
        refuse("scale_groups_unverified")
    by_id = {row["id"]: row for row in rows if type(row["id"]) is int and row["id"] > 0}
    if len(by_id) != len(rows) or not set(groups) <= by_id.keys():
        refuse("scale_groups_unverified")
    admins = [row["id"] for row in rows if row["name"] == "builtin_administrators"]
    if not admins:
        refuse("scale_admin_group_missing")
    if len(admins) != 1:
        refuse("scale_groups_unverified")
    admin = admins[0]
    if admin in groups:
        refuse("scale_admin_group")
    for group in groups:
        row = by_id[group]
        if not all(
            isinstance(row[key], list) and all(isinstance(c, str) for c in row[key])
            for key in ("sudo_commands", "sudo_commands_nopasswd")
        ):
            refuse("scale_groups_unverified")
        if row["sudo_commands"] or row["sudo_commands_nopasswd"]:
            refuse("scale_group_sudo")
except (OSError, subprocess.CalledProcessError, ValueError, KeyError, TypeError):
    refuse("scale_groups_unverified")
if not isinstance(user["sudo_commands"], list) or not all(isinstance(c, str) for c in user["sudo_commands"]):
    sys.exit(1)
if user["sudo_commands"]:
    refuse("scale_password_sudo")
commands = user["sudo_commands_nopasswd"]
""" + _CHECK_COMMANDS + r"""
if expected and commands != json.loads(expected)["sudo_commands_nopasswd"]:
    sys.exit(1)
print(f"{identifier}:{home}")
"""
        return [
            f"command -v midclt >/dev/null 2>&1 || {_refusal_command('scale_midclt_missing')}",
            f"svc_query={shlex.quote(query)}",
            f"svc_options={shlex.quote(options)}",
            f"scale_allowed={shlex.quote(allowed)}",
            "scale_account() {",
            '  rows=$(midclt call user.query "$svc_query" "$svc_options") || return 1',
            f'  printf \'%s\\n\' "$rows" | python3 -I -c {shlex.quote(parse_account)} '
            '"$svc_user" "$1" "$scale_allowed"',
            "}",
            "if ! svc_account=$(scale_account ''); then",
            f'  printf \'{_BOOTSTRAP_REFUSAL_PREFIX}%s\\n\' "${{svc_account:-scale_account_unverified}}" >&2',
            "  exit 1",
            "fi",
            'svc_id=${svc_account%%:*}',
            'home_dir=${svc_account#*:}',
        ]

    @staticmethod
    def _core_account_query_lines(install: bool) -> list[str]:
        # CORE 13 uses sudo_nopasswd + sudo_commands instead of SCALE's two lists.
        fields = ["id", "username", "home", "uid", "builtin", "local", "group", "groups",
                  "sudo", "sudo_nopasswd", "sudo_commands"]
        options = json.dumps({"select": fields}, separators=(",", ":"))
        parser = r"""
import json, sys
username, allowed = sys.argv[1:]
def refuse(code):
    print(code)
    sys.exit(1)
rows = json.load(sys.stdin)
if not isinstance(rows, list):
    sys.exit(1)
if rows == []:
    sys.exit(0)
if len(rows) != 1 or not isinstance(rows[0], dict):
    sys.exit(1)
user = rows[0]
group = user["group"]
if not isinstance(group, dict):
    sys.exit(1)
gid = group.get("bsdgrp_gid", group.get("gid"))
group_sudo = group.get("bsdgrp_sudo", False)
commands = user["sudo_commands"]
home = user["home"]
if (user["username"] != username
    or type(user["local"]) is not bool or type(user["builtin"]) is not bool
    or type(user["id"]) is not int or user["id"] <= 0
    or type(user["uid"]) is not int or user["uid"] < 0
    or type(gid) is not int or gid < 0
    or type(group_sudo) is not bool
    or not isinstance(user["groups"], list)
    or type(user["sudo"]) is not bool or type(user["sudo_nopasswd"]) is not bool
    or not isinstance(commands, list) or not all(isinstance(c, str) for c in commands)
    or not isinstance(home, str)):
    sys.exit(1)
if user["uid"] == 0 or gid == 0 or group_sudo:
    refuse("core_account_unsafe")
if user["groups"]:
    import os
    if 0 in os.getgrouplist(username, gid):
        refuse("core_account_unsafe")
if (commands or user["sudo"]) and (not commands or user["sudo_nopasswd"] is not True):
    refuse("core_account_unsafe")
""" + _CHECK_COMMANDS + r"""
if user["local"] is not True or user["builtin"] is not False:
    refuse("core_account_required")
if not home.isprintable() or any(part in (".", "..") for part in home.split("/")):
    sys.exit(1)
print(str(user["id"]) + ":" + home)
"""
        return [
            'svc_account=',
            f'if ! svc_user_json=$(midclt call user.query "$svc_query" {shlex.quote(options)}) || '
            f'! svc_account=$(printf \'%s\\n\' "$svc_user_json" | python3 -I -c {shlex.quote(parser)} '
            f'"$svc_user" {shlex.quote(_replaceable("core", install))}); then',
            f'  printf \'{_BOOTSTRAP_REFUSAL_PREFIX}%s\\n\' "${{svc_account:-core_account_unverified}}" >&2',
            '  exit 1',
            'fi',
            'svc_id=${svc_account%%:*}',
            'home_dir=${svc_account#*:}',
        ]

    @classmethod
    def _core_account_lookup_script(
        cls,
        create_payload: str | None = None,
        *,
        install: bool = True,
        invalid_home: bool = False,
        service_user: str | None = None,
    ) -> list[str]:
        """Resolve the CORE middleware account before anything on the host changes.

        TrueNAS CORE regenerates /etc/master.passwd from the middleware, so an
        account made with `pw useradd` disappears and cannot be granted sudo
        through `user.update` (#947). A missing account is created with one
        `user.create` call when the operator gave a home on a pool; otherwise
        bootstrap stops and asks for one. An existing account keeps its home.
        CORE13 reads uid for home permissions before its automatic allocation,
        so resolve the next UID read-only and send it explicitly on creation.
        """
        validated_user = (
            validate_posix_service_user(service_user) if service_user is not None else None
        )
        if invalid_home:
            missing_lines = [f"  {_refusal_command('core_home_invalid')}"]
        elif create_payload:
            missing_lines = [
                f"  core_uid_error() {{ {_refusal_command('core_uid_unavailable')}; }}",
                "  svc_uid=$(midclt call user.get_next_uid 2>/dev/null) || core_uid_error",
                "  case \"$svc_uid\" in ''|*[!0-9]*|0*) core_uid_error ;; esac",
                # Bound length before numeric tests; reject system/nobody IDs
                # and values outside a conservative signed 32-bit UID range.
                "  if [ \"${#svc_uid}\" -gt 10 ] || [ \"$svc_uid\" -lt 1000 ] ||",
                "     [ \"$svc_uid\" -gt 2147483647 ] || [ \"$svc_uid\" -eq 65534 ]; then",
                "    core_uid_error",
                "  fi",
                f"  create_payload={shlex.quote(create_payload)}",
                # The local template is a JSON object. Only validated decimal
                # digits cross into its numeric uid field; never eval output.
                '  create_payload=$(printf \'{"uid":%s,%s\' "$svc_uid" "${create_payload#?}")',
                '  if ! midclt call user.create "$create_payload" >/dev/null 2>&1; then',
                f"    {_refusal_command('core_create_failed')}",
                "  fi",
                "  account_created=1",
                "  echo TNJ_LEFT=created",
                *(f"  {line}" for line in cls._core_account_query_lines(install)),
                "  if [ -z \"$svc_id\" ]; then",
                f"    {_refusal_command('core_created_account_missing')}",
                "  fi",
            ]
        else:
            missing_lines = [f"  {_refusal_command('core_account_missing')}"]
        svc_query_line = (
            f'svc_query={shlex.quote(json.dumps([["username", "=", validated_user]], separators=(",", ":")))}'
            if validated_user is not None
            else 'svc_query=$(printf \'[["username","=","%s"]]\' "$svc_user")'
        )
        return [
            "case \"$svc_user\" in",
            "  ''|[!abcdefghijklmnopqrstuvwxyz_]*|*[!abcdefghijklmnopqrstuvwxyz0123456789_-]*)",
            f"    {_refusal_command('service_user_invalid')}",
            "    ;;",
            "esac",
            "if [ \"${#svc_user}\" -gt 32 ]; then",
            f"  {_refusal_command('service_user_invalid')}",
            "fi",
            "if ! command -v midclt >/dev/null 2>&1; then",
            f"  {_refusal_command('core_midclt_missing')}",
            "fi",
            "account_created=0",
            svc_query_line,
            *cls._core_account_query_lines(install),
            "if [ -z \"$svc_id\" ]; then",
            *missing_lines,
            "fi",
            "pool_root=/mnt",
            "case \"$home_dir\" in",
            "  \"$pool_root\"/?*) ;;",
            "  *)",
            f"    {_refusal_command('core_home_outside_mnt')}",
            "    ;;",
            "esac",
        ]

    @staticmethod
    def _linux_sudo_mode_probe() -> list[str]:
        patterns = "\n".join((*LINUX_SG_SES_SUDO_COMMANDS, *SMARTCTL_SUDO_COMMANDS, *LINUX_NVME_SUDO_COMMANDS))
        patterns = patterns.replace(r"\,", ",")
        return [
            f"  managed_patterns={shlex.quote(patterns)}",
            "  export LC_ALL=C",
            # LC_ALL=C. Compare numeric components, including patch levels.
            # A newer front end cannot add regex support to an older plugin.
            r"""  banner=$(timeout 3 sudo -V 2>/dev/null) || banner=
  release=$(printf '%s\n' "$banner" | awk '
    function consider(version,    v,i,key) {
      if (version !~ /^[0-9]+\.[0-9]+\.[0-9]+(p[0-9]+)?$/) { bad=1; return }
      split(version, v, /[.p]/)
      for (i in v) if (length(v[i]) > 4) { bad=1; return }
      key=sprintf("v%04d.%04d.%04d.%04d", v[1], v[2], v[3], v[4])
      if (!oldest || key < oldest) { oldest=key; selected=version }
    }
    NR == 1 { if (/^Sudo version / && NF == 3) consider($3); else bad=1 }
    /^Sudoers policy plugin version / { if (NF == 5) consider($5); else bad=1 }
    END { if (!bad && selected) print selected ":" (oldest >= "v0001.0009.0010.0000" ? "regex" : "exact") }
  ')
  release=${release:-unknown:exact}
  sudo_version=${release%:*}
  sudo_mode=${release#*:}""",
        ]

    @classmethod
    def _linux_sudo_checks(cls) -> list[str]:
        # Support only direct, unquoted includedir directives in the conventional
        # Linux root policy, not arbitrary include graphs. The default visudo
        # report must confirm the root and final file, not just fragment syntax.
        return [
            "  sudoers_dir=",
            "  export LC_ALL=C",
            f"  command -v visudo >/dev/null 2>&1 || {_refusal_command('sudo_visudo_required')}",
            f"  command -v timeout >/dev/null 2>&1 || {_refusal_command('sudo_timeout_required')}",
            f"  [ -f /etc/sudoers ] && [ -r /etc/sudoers ] || {_refusal_command('sudo_root_unavailable')}",
            f"  policy=$(head -c 65537 /etc/sudoers && printf '.') || {_refusal_command('sudo_root_read_failed')}",
            "  policy=${policy%.}",
            f"  [ ${{#policy}} -le 65536 ] || {_refusal_command('sudo_root_too_large')}",
            "  included_dirs=$(printf '%s\\n' \"$policy\" | awk '",
            r"    /\\$/ && ($0 !~ /^[ \t]*#/ || $0 ~ /^[ \t]*#[+-]?[0-9]/) { bad=1 }",
            "    $1 ~ /^[@#]include/ {",
            "      if (($1 != \"#includedir\" && $1 != \"@includedir\") ||",
            "          ($2 != \"/etc/sudoers.d\" && $2 != \"/usr/local/etc/sudoers.d\") ||",
            "          (NF > 2 && $3 !~ /^#/)) bad=1; else dirs[$2]=1",
            "    }",
            "    END { if (bad) exit 1; for (dir in dirs) print dir }",
            f"  ') || {_refusal_command('sudo_include_unsupported')}",
            f"  for candidate in {' '.join(SUDOERS_DIR_CANDIDATES)}; do",
            "    if printf '%s\\n' \"$included_dirs\" | grep -Fxq \"$candidate\"; then",
            "      sudoers_dir=$candidate; break",
            "    fi",
            "  done",
            f"  [ -n \"$sudoers_dir\" ] || {_refusal_command('sudo_includedir_missing')}",
            '  target="$sudoers_dir/truenas-jbod-ui-$svc_user"',
            '  [ ! -L "$target" ] && { [ ! -e "$target" ] || [ -f "$target" ]; } || ' + _refusal_command("sudo_file_type"),
            *cls._linux_sudo_mode_probe(),
        ]

    @staticmethod
    def _exact_sudo_script(service_user: str, platform: str, mdadm: bool, writes: bool) -> str:
        # Filter names *before* newline framing, then accept
        # only whole devices the inventory readers use. Never emit a raw glob.
        service_user = validate_posix_service_user(service_user)
        return "\n".join([
            f"user={shlex.quote(service_user)}",
            f"platform={shlex.quote(platform)}",
            f"writes={int(writes)}",
            f"limit() {{ {_refusal_command('sudo_rule_limit')}; }}",
            r"""cd /dev
count=0
identified=0
unread_shelves=
grant() {
    count=$((count + 1))
    [ "$count" -le 4096 ] || limit
    printf '%s ALL=(root) NOPASSWD: %s\n' "$user" "$1"
}
printf 'Defaults:%s !requiretty\n' "$user"
""",
            'grant "/usr/sbin/mdadm --detail --scan"' if mdadm else "",
            r"""base_count=$count
smart_bins=
smart_cost=0
for binary in /usr/sbin/smartctl /usr/local/sbin/smartctl; do
    if [ -f "$binary" ] && [ -x "$binary" ]; then
        smart_bins="$smart_bins $binary"
        smart_cost=$((smart_cost + 2))
    fi
done
devices=$(
    for name in sg* sd* hd* vd* xvd* dasd* mmcblk* boot nvme* disk/by-id/scsi-*; do
        case "$name" in *[!a-zA-Z0-9_./+-]*) continue ;; esac
        printf '%s\n' "$name"
    done | awk -v platform="$platform" '
        /^sg[0-9]+$/ || /^nvme[0-9]+(n[0-9]+)?$/ || /^sd[a-z]+$/ { print; next }
        platform == "linux" && (/^(hd|vd|xvd|dasd)[a-z]+$/ || /^mmcblk[0-9]+$/ || $0 == "boot") { print }
        platform == "quantastor" && /^disk\/by-id\/scsi-[a-zA-Z0-9_+.-]+$/ && !/-part[0-9]+$/ { print }
    '
)
for node in $devices; do
    dev=/dev/$node
    case "$node" in
        sg*)
            [ -c "$node" ] && [ ! -L "$node" ] || continue
            # As in inventory_sources (#1314), skip only a complete, consistent
            # storage-device INQUIRY with EncServ clear. Ambiguity needs AES.
            id=/sys/class/scsi_generic/$node/device
            if type=$(cat "$id/type" 2>/dev/null) && inq=$(od -An -tu1 -v -N260 "$id/inquiry" 2>/dev/null); then
                case "$type" in 0|1|4|5|7|14)
                    set -f; set -- $inq; set +f
                    if [ $# -ge 36 ] && [ $# -ge $(($5 + 5)) ] && [ "$1" = "$type" ] && [ $(($7 & 64)) -eq 0 ]; then
                        continue
                    fi ;;
                esac
            fi
            grant "/usr/bin/sg_ses -p aes $dev"
            grant "/usr/bin/sg_ses -p ec $dev"
            grant "/usr/bin/sg_ses --join --filter $dev"
            # Identify uses the AES device slot number, not the element
            # index or the position in the list. Never guess a range.
            [ "$writes" = 1 ] || continue
            if aes=$(timeout 3 /usr/bin/sg_ses -p aes "$dev" 2>/dev/null); then :; else
                [ $? -ne 124 ] || unread_shelves="$unread_shelves $dev"
                continue
            fi
            slots=$(printf '%s\n' "$aes" | awk '
                tolower($0) ~ /^[ \t]*element type:/ {
                    slots = tolower($0) ~ /^[ \t]*element type:[ \t]*(array[ \t]+)?device slot[ \t]*(,|$)/
                    next
                }
                slots && tolower($0) ~ /device slot number:[ \t]*[0-9]+[ \t]*$/ {
                    sub(/^.*:[ \t]*/, "")
                    if ($1+0 < 256 && !seen[$1+0]++) print $1+0
                }')
            for slot in $slots; do
                grant "/usr/bin/sg_ses --dev-slot-num\=$slot --set\=ident $dev"
                grant "/usr/bin/sg_ses --dev-slot-num\=$slot --clear\=ident $dev"
                identified=1
            done
            continue ;;
        nvme*n*)
            [ -b "$node" ] && [ ! -L "$node" ] || continue
            if [ "$platform" = linux ]; then grant "/usr/sbin/nvme id-ns -o json $dev"; fi ;;
        nvme*)
            [ -c "$node" ] && [ ! -L "$node" ] || continue
            if [ "$platform" = linux ]; then
                grant "/usr/sbin/nvme smart-log -o json $dev"
                grant "/usr/sbin/nvme id-ctrl -o json $dev"
            fi ;;
        boot|disk/by-id/*) [ -b "$node" ] || continue ;;
        *) [ -b "$node" ] && [ ! -L "$node" ] || continue ;;
    esac
    # Only generic Linux boot media force a smartctl device type.
    options=-x
    if [ "$node" = boot ]; then options='-d scsi -x'; fi
    # Check the rule budget for both reader forms on every installed binary before granting this device.
    [ $((count + smart_cost)) -le 4096 ] || limit
    for binary in $smart_bins; do
        grant "$binary $options -j $dev"
        grant "$binary $options $dev"
    done
done""",
            f'[ "$count" -gt "$base_count" ] || {_refusal_command("sudo_no_devices")}',
            'if [ "$writes" = 1 ] && [ "$identified" = 0 ]; then install_sudo=read_no_slots; fi',
        ])

    @classmethod
    def _linux_sudo_policy_script(
        cls, service_user: str, platform: str, commands: tuple[str, ...], *, remove: bool = False,
    ) -> str:
        sudoers_filename = cls._sudoers_filename(service_user)
        return "\n".join([
            *cls._linux_sudo_checks(),
            f"  make_dirs \"$sudoers_dir\" || {_refusal_command('sudo_includedir_unwritable')}",
            f"  sudoers_filename={shlex.quote(sudoers_filename)}",
            '  sudoers_path="$sudoers_dir/$sudoers_filename"',
            f"  svc_user={shlex.quote(service_user)}",
            f"  remove_other={int(remove)}",
            '  exec 9<"$sudoers_dir"; flock -n 9 || exit 1',
            '  temp_sudoers_path=$(mktemp "$sudoers_dir/.jbod-new.XXXXXX")',
            '  policy_check=$(mktemp "$sudoers_dir/.jbod-policy.XXXXXX") || { rm -f "$temp_sudoers_path"; exit 1; }',
            TRANSACTION, SCAN,
            "  check_sudo_policy() {",
            "    if ! (ulimit -f 128 && timeout 10 visudo -c > \"$policy_check\" 2>&1); then",
            f"      {_refusal_command('sudo_validation_failed')}",
            "    fi",
            "    grep -Fxq '/etc/sudoers: parsed OK' \"$policy_check\" ||",
            f"      {_refusal_command('sudo_root_unsupported')}",
            "  }",
            "  check_sudo_policy",
            '  if [ "$sudo_mode" = regex ]; then',
            "    cat > \"$temp_sudoers_path\" <<'EOF_SUDOERS'",
            cls._render_sudoers(service_user, platform, commands),
            "EOF_SUDOERS",
            # Keep the actual grant level for the final, post-visudo receipt.
            "  else {",
            cls._exact_sudo_script(
                service_user, platform, mdadm="/usr/sbin/mdadm --detail --scan" in commands,
                writes=all(command in commands for command in LINUX_SG_SES_SUDO_COMMANDS[3:]),
            ),
            '  } > "$temp_sudoers_path"',
            '    for dev in $unread_shelves; do echo "TNJ_SHELF_UNREAD=$dev"; done',
            "  fi",
            '  chmod 440 "$temp_sudoers_path"',
            '  timeout 10 visudo -cf "$temp_sudoers_path" >/dev/null 2>&1 ||',
            f"    {_refusal_command('sudo_fragment_invalid')}",
            '  scan_grants',
            '  if [ -f "$sudoers_path" ]; then save_fragment "$sudoers_path"; fi',
            "  trap 'set +e; rm -f \"$sudoers_path\" || echo \"TNJ_LEFT=sudo_file:$sudoers_path\"; finish_policy' EXIT",
            '  mv -T "$temp_sudoers_path" "$sudoers_path"',
            "  check_sudo_policy",
            '  grep -Fxq "$sudoers_path: parsed OK" "$policy_check" ||',
            f"    {_refusal_command('sudo_fragment_unconfirmed')}",
            '  effective_grants; require_dedicated',
            '  echo "TNJ_EFFECTIVE=$effective"',
            '  install_key',
            '  trap - EXIT HUP INT TERM PIPE',
            '  committed=1',
            '  finish_policy',
            '  permission_target="$sudoers_path"',
        ])

    @staticmethod
    def _sudoers_filename(service_user: str) -> str:
        validated_user = validate_posix_service_user(service_user)
        return f"truenas-jbod-ui-{validated_user}"

    @classmethod
    def build_sudoers_preview(
        cls,
        service_user: str,
        platform: str,
        *,
        install_sudo_rules: bool = True,
        allow_write_commands: bool = False,
        requested_commands: list[str] | tuple[str, ...] | None = None,
    ) -> dict[str, object]:
        service_user = validate_posix_service_user(service_user)
        filename = cls._sudoers_filename(service_user)
        path_candidates = [f"{directory}/{filename}" for directory in SUDOERS_DIR_CANDIDATES]
        if platform == "ipmi":
            return {
                "enabled": False,
                "filename": filename,
                "path_candidates": [],
                "detail": IPMI_BOOTSTRAP_UNSUPPORTED_DETAIL,
                "content": f"# {IPMI_BOOTSTRAP_UNSUPPORTED_DETAIL}\n",
                "dropped_command_names": [],
            }
        if platform == "esxi":
            return {
                "enabled": False,
                "filename": filename,
                "path_candidates": path_candidates,
                "detail": ESXI_BOOTSTRAP_UNSUPPORTED_DETAIL,
                "content": (
                    "# VMware ESXi does not use the Linux sudoers/bootstrap flow.\n"
                    "# Keep the saved SSH credentials or key directly on the system entry instead.\n"
                ),
                "dropped_command_names": [],
            }
        if not install_sudo_rules:
            if platform in {"core", "scale"}:
                return {
                    "enabled": False,
                    "filename": "midclt user.update USER_ID",
                    "path_candidates": [],
                    "detail": (
                        f"Command-limited sudo is currently off, so {platform.upper()} bootstrap would skip running "
                        "the middleware user.update permission command."
                    ),
                    "content": f"# {platform.upper()} midclt permission update disabled for this bootstrap run.\n",
                    "dropped_command_names": [],
                }
            return {
                "enabled": False,
                "filename": filename,
                "path_candidates": path_candidates,
                "detail": (
                    "Command-limited sudo is currently off, so bootstrap would skip writing a sudoers file "
                    "for the final service account."
                ),
                "content": "# Sudo rules disabled for this bootstrap run.\n",
                "dropped_command_names": [],
            }
        if any(cls._sudo_command_contains_credentials(command) for command in requested_commands or ()):
            raise ValueError(
                "Sudoers preview cannot display commands with credential-shaped arguments."
            )
        dropped_command_names = cls._dropped_requested_sudo_command_names(
            platform,
            requested_commands,
        )
        if platform in {"core", "scale"}:
            if platform == "scale":
                payload = cls._build_scale_midclt_user_update_payload(
                    requested_commands, allow_write_commands=allow_write_commands,
                )
                command = f"midclt call user.update USER_ID {shlex.quote(payload)}"
                detail = (
                    f"TrueNAS SCALE requires an existing local service account. Bootstrap looks up {service_user}, "
                    "replaces its passwordless sudo command list, then verifies the list with user.query. "
                )
            else:
                command = cls._build_core_midclt_user_update_command(
                    "USER_ID", requested_commands=requested_commands, allow_write_commands=allow_write_commands,
                )
                detail = (
                    "TrueNAS CORE bootstrap runs this same one-line middleware command after resolving "
                    f"USER_ID for {service_user} on the host. If {service_user} does not exist yet, "
                    f"{CORE_SERVICE_HOME_FIELD_HELP} first. "
                )
            return {
                "enabled": True,
                "filename": "midclt user.update USER_ID",
                "path_candidates": [],
                "detail": detail + (
                    "Read commands plus the opted-in identify and disk inventory write commands are included."
                    if allow_write_commands
                    else "Only read commands are included; write actions are not granted."
                ),
                "write_commands_included": allow_write_commands,
                "dropped_command_names": dropped_command_names,
                "content": command + "\n",
            }
        return {
            "enabled": True,
            "filename": filename,
            "path_candidates": path_candidates,
            "detail": (
                "This preview shows regex rules for sudo 1.9.10 or newer. Check setup reports the host's mode. "
                "Older or unknown versions use exact per-device rules. This preview cannot see the host's devices. "
                "Re-run setup after adding or replacing disks or changing physical paths in that mode. "
                "Bootstrap requires a directly included sudoers.d directory and checks the policy with visudo. "
                + (
                    "Identify requested. In exact mode, setup installs read-only rules if it finds no SES slots."
                    if allow_write_commands
                    else "Only read commands are included; write actions are not granted."
                )
            ),
            "write_commands_included": allow_write_commands,
            "dropped_command_names": dropped_command_names,
            "content": cls._build_sudoers_content(
                service_user,
                platform,
                requested_commands,
                allow_write_commands=allow_write_commands,
            ),
        }

    @classmethod
    def _build_sudoers_content(
        cls,
        service_user: str,
        platform: str,
        requested_commands: list[str] | tuple[str, ...] | None = None,
        *,
        allow_write_commands: bool = False,
    ) -> str:
        service_user = validate_posix_service_user(service_user)
        if platform == "esxi":
            raise ValueError(ESXI_BOOTSTRAP_UNSUPPORTED_DETAIL)
        commands = cls._resolve_sudo_commands(
            platform,
            requested_commands,
            allow_write_commands=allow_write_commands,
        )
        return cls._render_sudoers(service_user, platform, commands)

    @staticmethod
    def _render_sudoers(service_user: str, platform: str, commands: tuple[str, ...]) -> str:
        alias_name = f"JBODMAP_{re.sub(r'[^A-Z0-9]+', '_', platform.upper())}_CMDS"
        lines = [
            f"# Managed by truenas-jbod-ui admin bootstrap for {service_user}",
            f"Defaults:{service_user} !requiretty",
        ]
        wrapped_commands = ", \\\n  ".join(commands)
        lines.append(f"Cmnd_Alias {alias_name} = {wrapped_commands}")
        lines.append(f"{service_user} ALL=(root) NOPASSWD: {alias_name}")
        return "\n".join(lines) + "\n"

    @classmethod
    def _build_scale_midclt_user_update_payload(
        cls,
        requested_commands: list[str] | tuple[str, ...] | None = None,
        *,
        allow_write_commands: bool = False,
    ) -> str:
        commands = cls._resolve_sudo_commands(
            "scale", requested_commands, allow_write_commands=allow_write_commands,
        )
        return json.dumps({"sudo_commands_nopasswd": commands}, separators=(",", ":"))

    @classmethod
    def _build_core_midclt_user_update_payload(
        cls,
        requested_commands: list[str] | tuple[str, ...] | None = None,
        *,
        allow_write_commands: bool = False,
    ) -> str:
        return json.dumps(
            {
                "sudo": True,
                "sudo_nopasswd": True,
                "sudo_commands": list(
                    cls._resolve_sudo_commands(
                        "core",
                        requested_commands,
                        allow_write_commands=allow_write_commands,
                    )
                ),
            },
            separators=(",", ":"),
        )

    @staticmethod
    def _build_core_midclt_user_create_payload(
        service_user: str,
        service_shell: str,
        service_home: str,
        public_key: str,
    ) -> str:
        """JSON template for `midclt call user.create` of a missing CORE account.

        The remote missing-account branch adds a validated user.get_next_uid
        result before creation, ahead of CORE13's home-permission stage.
        The middleware makes the home with ``home_mode``, owns it and writes
        authorized_keys from ``sshpubkey``. No password is sent; the account
        logs in by key only. Grants are added afterwards by `user.update`.
        """
        service_user = validate_posix_service_user(service_user)
        return json.dumps(
            {
                "username": service_user,
                "full_name": CORE_SERVICE_ACCOUNT_FULL_NAME,
                "group_create": True,
                "home": service_home,
                "home_mode": "700",
                "shell": service_shell,
                "password_disabled": True,
                "smb": False,
                "sshpubkey": public_key,
            },
            separators=(",", ":"),
        )

    @classmethod
    def _build_core_midclt_user_update_command(
        cls,
        user_id: str,
        *,
        requested_commands: list[str] | tuple[str, ...] | None = None,
        allow_write_commands: bool = False,
    ) -> str:
        payload = cls._build_core_midclt_user_update_payload(
            requested_commands,
            allow_write_commands=allow_write_commands,
        )
        return f"midclt call user.update {shlex.quote(str(user_id))} {shlex.quote(payload)}"

    @classmethod
    def _resolve_sudo_commands(
        cls,
        platform: str,
        requested_commands: list[str] | tuple[str, ...] | None = None,
        *,
        allow_write_commands: bool = False,
    ) -> tuple[str, ...]:
        if platform == "ipmi":
            raise ValueError(IPMI_BOOTSTRAP_UNSUPPORTED_DETAIL)
        if platform not in READ_SUDO_COMMANDS_BY_PLATFORM:
            raise ValueError("Command-limited sudo bootstrap is unsupported for this platform.")
        normalized_requested = cls._normalize_requested_sudo_commands(requested_commands or [])
        allowed_requested_reads = set(READ_SUDO_COMMANDS_BY_PLATFORM[platform])
        allowed_requested_reads.update(SUPPLEMENTAL_READ_SUDO_COMMANDS_BY_PLATFORM.get(platform, ()))
        requested_reads = tuple(
            command for command in normalized_requested if command in allowed_requested_reads
        )
        write_supplements = (
            SUPPLEMENTAL_WRITE_SUDO_COMMANDS_BY_PLATFORM.get(platform, ())
            if allow_write_commands
            else ()
        )
        if normalized_requested:
            commands = cls._dedupe_commands(
                (
                    *requested_reads,
                    *SUPPLEMENTAL_READ_SUDO_COMMANDS_BY_PLATFORM.get(platform, ()),
                    *write_supplements,
                )
            )
        else:
            commands = cls._dedupe_commands(
                (
                    *READ_SUDO_COMMANDS_BY_PLATFORM[platform],
                    *write_supplements,
                )
            )
        if not commands:
            raise ValueError("No command-limited sudo policy is available for this platform.")
        return commands

    @classmethod
    def _dropped_requested_sudo_command_names(
        cls,
        platform: str,
        requested_commands: list[str] | tuple[str, ...] | None,
    ) -> list[str]:
        """Return basename-only labels for requested commands the policy omitted."""

        allowed_commands = set(READ_SUDO_COMMANDS_BY_PLATFORM.get(platform, ()))
        allowed_commands.update(WRITE_SUDO_COMMANDS_BY_PLATFORM.get(platform, ()))
        names: list[str] = []
        for command in cls._normalize_requested_sudo_commands(requested_commands or ()):
            if command in allowed_commands:
                continue
            try:
                tokens = shlex.split(command)
            except ValueError:
                tokens = command.split()
            if not tokens:
                continue
            name = Path(tokens[0]).name
            if not re.fullmatch(r"[A-Za-z0-9._+-]{1,64}", name) or name in names:
                continue
            names.append(name)
        return names

    @classmethod
    def _normalize_requested_sudo_commands(cls, commands: list[str] | tuple[str, ...]) -> tuple[str, ...]:
        normalized: list[str] = []
        for command in commands:
            cleaned = cls._normalize_requested_sudo_command(command)
            if cleaned and cleaned not in normalized:
                normalized.append(cleaned)
        return tuple(normalized)

    @staticmethod
    def _normalize_requested_sudo_command(command: str) -> str | None:
        raw_command = str(command or "").strip()
        if not raw_command:
            return None
        try:
            tokens = shlex.split(raw_command)
        except ValueError:
            tokens = raw_command.split()

        if not tokens or tokens[0] != "sudo":
            return None

        remainder = tokens[1:]
        while remainder and remainder[0].startswith("-"):
            remainder.pop(0)
        if not remainder:
            return None

        executable = remainder[0]
        args = remainder[1:]
        executable_name = Path(executable).name.lower()

        if executable_name == "sg_ses":
            target_device = next(
                (arg for arg in reversed(args) if re.fullmatch(r"/dev/sg[0-9]+", arg)),
                None,
            )
            page_name = None
            for index, arg in enumerate(args):
                if arg == "-p" and index + 1 < len(args):
                    candidate = args[index + 1].lower()
                    if candidate in {"aes", "ec"}:
                        page_name = candidate
                        break
                if arg.lower() in {"aes", "ec"}:
                    page_name = arg.lower()
                    break
            if target_device and page_name:
                return f"{executable} ^-p {page_name} /dev/sg[0-9]+$"
            if target_device and "--join" in args and "--filter" in args:
                return f"{executable} ^--join --filter /dev/sg[0-9]+$"
            if target_device and any(arg == "--set=ident" for arg in args):
                return f"{executable} ^--dev-slot-num=[0-9]+ --set=ident /dev/sg[0-9]+$"
            if target_device and any(arg == "--clear=ident" for arg in args):
                return f"{executable} ^--dev-slot-num=[0-9]+ --clear=ident /dev/sg[0-9]+$"

        if executable_name == "sesutil" and len(args) >= 5 and args[:2] == ["locate", "-u"]:
            state = args[-1].lower()
            if args[2].startswith("/dev/ses") and state in {"on", "off"}:
                return f"{executable} ^locate -u /dev/ses[0-9]+ [0-9]+ {state}$"

        if executable_name == "mprutil":
            if len(args) >= 2 and args[0].lower() == "show":
                subcommand = args[1].lower()
                if subcommand in CORE_MPRUTIL_SHOW_COMMANDS:
                    return f"{executable} show {subcommand}"
            if len(args) >= 4 and args[0].lower() == "-u" and args[2].lower() == "show":
                subcommand = args[3].lower()
                if subcommand in CORE_MPRUTIL_UNIT_SHOW_COMMANDS:
                    return f"{executable} ^-u [0-9]+ show {subcommand}$"

        if executable_name == "dmidecode":
            lowered_args = [arg.lower() for arg in args]
            if ("-t" in lowered_args or "--type" in lowered_args) and any(
                token in lowered_args for token in {"slot", "9"}
            ):
                return f"{executable} -t slot"

        if executable_name == "tail":
            lowered_args = [arg.lower() for arg in args]
            if "/var/log/messages" in args and "-n" in lowered_args:
                return f"{executable} -n 4000 /var/log/messages"

        return shlex.join([executable, *args])

    @staticmethod
    def _sudo_command_contains_credentials(command: str) -> bool:
        raw_command = str(command or "")
        redacted_command = redact_ssh_command(raw_command)
        try:
            return shlex.split(redacted_command) != shlex.split(raw_command)
        except ValueError:
            return redacted_command != raw_command

    @staticmethod
    def _dedupe_commands(commands: tuple[str, ...] | list[str]) -> tuple[str, ...]:
        seen: set[str] = set()
        deduped: list[str] = []
        for command in commands:
            cleaned = str(command or "").strip()
            if not cleaned or cleaned in seen:
                continue
            seen.add(cleaned)
            deduped.append(cleaned)
        return tuple(deduped)

    @staticmethod
    def _parse_output(stdout: str) -> dict[str, str]:
        parsed: dict[str, str] = {}
        for line in stdout.splitlines():
            if line.startswith("BOOTSTRAP_SERVICE_USER="):
                parsed["service_user"] = line.split("=", 1)[1].strip()
            elif line.startswith("BOOTSTRAP_SERVICE_HOME="):
                parsed["service_home"] = line.split("=", 1)[1].strip()
            elif line.startswith("BOOTSTRAP_AUTHORIZED_KEYS_PATH="):
                parsed["authorized_keys_path"] = line.split("=", 1)[1].strip()
            elif line.startswith("BOOTSTRAP_SUDOERS_PATH="):
                parsed["sudoers_path"] = line.split("=", 1)[1].strip()
            elif line.startswith("BOOTSTRAP_SUDO_RULES_INSTALLED="):
                parsed["sudo_rules_installed"] = line.split("=", 1)[1].strip()
            elif line.startswith("BOOTSTRAP_PERMISSION_TARGET="):
                parsed["permission_target"] = line.split("=", 1)[1].strip()
            elif line.startswith("BOOTSTRAP_ACCOUNT_CREATED="):
                parsed["account_created"] = line.split("=", 1)[1].strip()
        return parsed
