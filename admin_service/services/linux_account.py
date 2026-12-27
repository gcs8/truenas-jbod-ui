"""Create the service account on Linux and QuantaStor, and undo it if setup stops.

This runs as root on other people's servers. The undo removes only what this run
made and can prove it made. Everything else stays, and setup names it.
"""

import re


# Read-only. Which groups would useradd put a new account in? A group can also
# still list the name of an account that was removed.
PLANNED_GROUPS = r"""
planned_groups() {
    defaults=$(useradd -D 2>/dev/null || :)
    own=$(cat /usr/etc/login.defs /etc/login.defs /etc/login.defs.d/*.defs 2>/dev/null |
        awk '$1 == "USERGROUPS_ENAB" { gsub(/"/, "", $2); own=tolower($2) } END { print own }')
    planned=$({ timeout 10 getent group 2>/dev/null || cat /etc/group; } | awk -F: -v user="$svc_user" -v own="$own" \
        -v base="$(printf '%s\n' "$defaults" | sed -n 's/^GROUP=//p')" \
        -v extra="$(printf '%s\n' "$defaults" | sed -n 's/^GROUPS=//p')" '
        BEGIN {
            n=split(extra, list, ","); for (i=1;i<=n;i++) given[list[i]]=1
            if (own != "yes" && length(base)) given[base]=1
        }
        {
            hit=(($1 in given) || ($3 in given))
            n=split($4, list, ","); for (i=1;i<=n;i++) if (list[i] == user) hit=1
            if (hit && $1 !~ / /) print $1 ":" $3
        }')
    groups=$(printf '%s\n' "$planned" | cut -d: -f1 | tr '\n' ' ')
    gids=$(printf '%s\n' "$planned" | cut -d: -f2 | tr '\n' ' ')
    if [ "$own" = yes ]; then groups="$groups $svc_user"; fi
}
"""

# Both runners use /bin/sh even when the account has no interactive login shell.
KEY_RUN = r"""
as_service() (
    export home_dir pubkey uid
    if command -v runuser >/dev/null; then runuser -u "$svc_user" -- /bin/sh -c "$1" 9<&-
    else su -s /bin/sh -c "$1" "$svc_user" 9<&-; fi
)
command -v runuser >/dev/null || command -v su >/dev/null || { echo TNJ_BOOTSTRAP_REFUSAL=key_runner >&2; exit 1; }
home_dir=$(awk -F: -v user="$svc_user" '$1 == user { print $6; exit }' /etc/passwd)
if [ -z "$home_dir" ]; then home_dir=$(getent passwd "$svc_user" | cut -d: -f6); fi
home_dir=${home_dir%/}  # With a slash at the end, a link looks like its target.
# Only descend through real root-owned directories with no group/other write.
# Give away the file first. After handing over .ssh, only the account may enter it.
protected() {
    case $1 in ''|/) return 0 ;; /*) ;; *) return 1 ;; esac
    protected "${1%/*}" && [ ! -L "$1" ] || return 1
    [ -e "$1" ] || return 0
    [ -d "$1" ] && case $(stat -c %u:%a "$1") in 0:*[0145][0145]) return 0 ;; esac
    return 1
}
key_step() {
    d=$home_dir/.ssh; k=$d/authorized_keys
    case $home_dir/ in /|//*|*/../*|*/./*|/root/*) echo TNJ_BOOTSTRAP_REFUSAL=key_home >&2; exit 1 ;; esac
    if protected "$d"; then
        (while [ ! -e "$home_dir/" ]; do home_dir=${home_dir%/*}; done; as_service '[ -x "$home_dir/" ]') ||
            { echo TNJ_BOOTSTRAP_REFUSAL=key_home >&2; exit 1; }
        if [ -L "$k" ] || [ -e "$k" ]; then
            [ ! -L "$k" ] && [ -f "$k" ] && case $(stat -c %u:%h "$k") in 0:1|"$uid:1") true ;; *) false ;; esac ||
                { echo TNJ_BOOTSTRAP_REFUSAL=key_file >&2; exit 1; }
        fi
        if [ "$1" = check ]; then echo TNJ_KEY_HOME; return; fi
        if [ ! -d "$d" ]; then
            umask 022; home_mode=755; make_dirs "$home_dir"; home_mode=
            # An access list of the folder above can have let the account in for a moment. Look again.
            [ -d "$home_dir" ] && protected "$home_dir" || { echo TNJ_BOOTSTRAP_REFUSAL=key_home >&2; exit 1; }
            mkdir -m 700 "$d"; made_dirs=$(printf '%s\n%s' "$d" "$made_dirs")
        else
            if [ -O "$k" ]; then chown -h "$uid" "$k"; fi
            chmod 700 "$d"
        fi
        chown -h "$uid" "$d"
    fi
    as_service "$2"
}
"""

KEY_CHECK = r"""
set -eu
refuse() { echo "TNJ_BOOTSTRAP_REFUSAL=$1" >&2; exit 1; }
[ "$uid" -gt 0 ] && [ "$(id -u)" = "$uid" ] || refuse key_runner
case $home_dir in /*) ;; *) refuse key_home ;; esac
[ ! -L "$home_dir" ] || [ "$(stat -c %u "$home_dir")" = 0 ] || refuse key_home
[ -d "$home_dir" ] && [ -x "$home_dir" ] && { [ -O "$home_dir" ] || [ "$(stat -Lc %u "$home_dir")" = 0 ]; } || refuse key_home
ssh_dir=$home_dir/.ssh
authorized_keys_path=$ssh_dir/authorized_keys
replace=
for reason in key_directory key_file; do
    if [ "$reason" = key_directory ]; then item=$ssh_dir; else item=$authorized_keys_path; fi
    [ ! -L "$item" ] || refuse "$reason"
    source=$item
    # A stopped rename can leave the old name parked until the next setup.
    if [ -z "$replace" ] && [ ! -e "$item" ] && [ -e "$item.before-tnj-pending" ]; then source=$item.before-tnj-pending; fi
    [ -e "$source" ] || break
    [ ! -L "$source" ] || refuse "$reason"
    if [ "$item" = "$ssh_dir" ]; then [ -d "$source" ] || refuse key_directory
    else [ -f "$source" ] && [ "$(stat -c %h "$source")" = 1 ] || refuse key_file; fi
    if [ "$(stat -c %u "$source")" = 0 ]; then
        if [ -z "$replace" ]; then
            # In a sticky folder only its owner can rename what belongs to root.
            [ -w "${item%/*}" ] && { [ ! -k "${item%/*}" ] || [ -O "${item%/*}" ]; } || refuse "$reason"
            replace=$item; original=$source; fi
    else [ -O "$source" ] && [ "$item" = "$source" ] || refuse "$reason"; fi
    if [ "$item" = "$ssh_dir" ]; then authorized_keys_path=$source/authorized_keys; fi
done
if [ -n "$replace" ]; then echo TNJ_KEY_COPY
elif [ -d "$ssh_dir" ]; then [ -x "$ssh_dir" ] || refuse key_directory
else [ -w "$home_dir" ] || refuse key_home; fi
"""

KEY_PREPARE = r"""
keys_new=0; key_added=0; dir_new=0
undo_key() {
    set +e
    if [ -n "${replace:-}" ]; then
        if [ ! -e "$replace" ] && [ -e "$pending" ]; then mv -nT "$pending" "$replace"; fi
        if [ -n "${staged:-}" ]; then rm -f "$new"; [ "$new" = "$staged" ] || rmdir "$staged"; fi
        return
    fi
    if [ "$keys_new" = 1 ] && [ ! -L "$authorized_keys_path" ] && [ -f "$authorized_keys_path" ] &&
       contents=$(cat "$authorized_keys_path"); then
        # The whole key, or the start of it if the disk was full.
        case $pubkey in "$contents"*) rm -f "$authorized_keys_path" ;; esac
    fi
    if [ "$key_added" = 1 ] && [ -e "$authorized_keys_path" ]; then echo "TNJ_LEFT=key:$authorized_keys_path"; fi
    if [ "$dir_new" = 1 ]; then rmdir "$ssh_dir" 2>/dev/null || echo "TNJ_LEFT=folder:$ssh_dir"; fi
}
trap undo_key EXIT
trap 'exit 1' HUP INT TERM PIPE
umask 077
if [ -n "${replace:-}" ]; then
    pending=$replace.before-tnj-pending
    if [ "$replace" = "$ssh_dir" ]; then
        staged=$(mktemp -d "$replace.new-XXXXXXXX"); previous=$original/authorized_keys; new=$staged/authorized_keys
    else staged=$(mktemp "$replace.new-XXXXXXXX"); previous=$original; new=$staged; fi
    if [ -r "$previous" ]; then cat "$previous" > "$new"
    elif [ -e "$previous" ] || [ ! -x "${previous%/*}" ]; then echo TNJ_KEY_UNREADABLE; fi
    authorized_keys_path=$new
else
    if [ ! -d "$ssh_dir" ]; then mkdir "$ssh_dir"; dir_new=1; fi
    chmod 700 "$ssh_dir"
fi
if [ ! -e "$authorized_keys_path" ]; then (set -C; : > "$authorized_keys_path"); keys_new=1; fi
[ -r "$authorized_keys_path" ] && [ -w "$authorized_keys_path" ] || chmod 600 "$authorized_keys_path"
"""

# Every step notes what it is about to make, so that undo_setup can tell this
# run's work from what was there before. Undo in reverse order.
UNDO = r"""
made_dirs=
account_made=0
home_new=0
home_listing=
mail_new=
make_dirs() {
    [ ! -d "$1" ] || return 0
    case ${1%/*} in ''|"$1") ;; *) make_dirs "${1%/*}" || return 1 ;; esac
    # Without -p, success proves that the folder is this run's own.
    # For a home, the mode is set as the folder is made: an access list of the folder above then never
    # lets anybody else in, and a folder or link that somebody else made there is not used.
    if mkdir ${home_mode:+-m "$home_mode"} "$1"; then made_dirs=$(printf '%s\n%s' "$1" "$made_dirs")
    else [ -z "${home_mode:-}" ] && [ -d "$1" ] && [ ! -L "$1" ]; fi
}
passwd_entry() { awk -F: -v user="$svc_user" '$1 == user' /etc/passwd; }
list_home() {
    { find "$home_dir" -type d -exec stat -c '%i %u %n' {} +
      find "$home_dir" ! -type d -exec stat -c '%i %u %s %Y %Z %n' {} +; } 2>/dev/null | sort
}
home_unchanged() {
    [ -d "$home_dir" ] && [ ! -L "$home_dir" ] && [ -n "$home_listing" ] && [ "$(list_home)" = "$home_listing" ]
}
undo_account() {
    [ "$account_made" != 0 ] || return 0
    # userdel without -r: it would also delete a home folder or mailbox that was there before.
    if [ -z "$(passwd_entry)" ] && ! id -u "$svc_user" >/dev/null 2>&1; then :
    elif [ "$account_made" = 1 ] && [ "$name_used" = 0 ] && [ "$(passwd_entry)" = "$account_entry" ] &&
       { [ "$home_new" = 0 ] || home_unchanged; } &&
       userdel "$svc_user" >/dev/null 2>&1 && [ -z "$(passwd_entry)" ]; then
        echo TNJ_REMOVED=account
        if [ "$home_new" = 1 ]; then rm -rf --one-file-system "$home_dir" 2>/dev/null; fi
        for box in $mail_new; do
            if [ -f "$box" ] && [ ! -L "$box" ] && [ ! -s "$box" ]; then rm -f "$box"; fi
        done
    elif [ "$account_made" = 1 ] && [ "$name_used" = 1 ]; then
        echo TNJ_LEFT=listed_account
    else
        echo TNJ_LEFT=account
    fi
    if [ "$home_new" = 1 ] && [ -e "$home_dir" ]; then echo "TNJ_LEFT=home:$home_dir"; fi
    for box in $mail_new; do if [ -e "$box" ]; then echo "TNJ_LEFT=mail:$box"; fi; done
}
undo_setup() {
    trap '' HUP INT TERM PIPE
    set +e
    printf '%s\n' "$made_dirs" | while IFS= read -r dir; do
        [ -n "$dir" ] && ! rmdir "$dir" 2>/dev/null && [ -d "$dir" ] || continue
        # A backup that has to stay names its own folder.
        case "$dir" in /var/lib/truenas-jbod-ui*) ;; *) echo "TNJ_LEFT=folder:$dir" ;; esac
    done
    undo_account
    echo TNJ_UNDO=done
}
"""

# account_made=maybe: useradd can fail after it wrote the account, and then
# nothing proves whose account it is.
CREATE = r"""
create_account() {
    export LC_ALL=C
    # userdel would also drop older entries for this name, so keep the account if there are any.
    name_used=0
    if grep -Eqs "(^|[:,])$svc_user([:,]|\$)" /etc/group /etc/gshadow /etc/shadow /etc/subuid /etc/subgid; then name_used=1; fi
    base=$(useradd -D 2>/dev/null) || base=HOME=/home
    base=$(printf '%s\n' "$base" | sed -n 's,/*$,,; s/^HOME=//p')
    planned_home=$base/$svc_user
    home_dir=$planned_home
    # home_listing stays empty unless the new folder is provably this run's own.
    [ -e "$home_dir" ] || [ -L "$home_dir" ] || home_new=1
    for box in "/var/mail/$svc_user" "/var/spool/mail/$svc_user"; do
        [ -e "$box" ] || [ -L "$box" ] || mail_new="$mail_new $box"
    done
    base_there=0
    if [ -d "$base" ]; then base_there=1; fi
    account_made=maybe
    useradd -m -s "$svc_shell" "$svc_user" >/dev/null 2>&1 || return 1
    account_made=1
    account_entry=$(passwd_entry)
    home_dir=$(printf '%s\n' "$account_entry" | cut -d: -f6)
    if [ "$home_dir" != "$planned_home" ]; then home_new=1
    elif [ "$home_new$base_there" = 11 ]; then home_listing=$(list_home); fi
}
"""

_PATH = r"/[A-Za-z0-9_.@+/-]{1,512}"
_LEFT = re.compile(rf"TNJ_LEFT=(account|listed_account|created|saved|saved_key|(?:key|folder|home|mail|sudo_file|sudo_backup|archive):{_PATH})")


def setup_notes(stdout: str, platform: str, user: str, *, refused: bool, home: str | None = None) -> str:
    """Say what a stopped setup removed and what it left, from bounded markers only."""
    lines = stdout.splitlines()
    left = []
    for line in lines:
        if not line.startswith("TNJ_LEFT="):
            continue
        if not (match := _LEFT.fullmatch(line)):
            left.append(f"Something in the home folder of {user} whose name can't be shown here.")
            continue
        kind, _, path = match[1].partition(":")
        left.append({
            "account": f"The account {user}. If nobody else made or uses it, run as root: userdel {user}",
            "listed_account": f"The account {user}. The host's group or ID files already named it, and userdel would drop those "
                              f"entries too. If you don't need them, run as root: userdel {user}",
            "created": f"The account {user}{f' and its home folder {home}' if home else ''}, made by this run. "
                       "If you don't need it, delete the user in Accounts > Users, then the folder.",
            "saved": f"The SSH key and the sudo commands, already saved for {user}. If you don't want them, edit the user in "
                     "Credentials > Users: remove this app's key and clear Allowed sudo commands with no password.",
            "saved_key": f"The SSH key, already saved for {user}. If you don't want it, remove it from the user in Credentials > Users.",
            "key": f"This app's SSH key. Delete its line in {path}",
            "folder": f"The folder {path}. If it isn't needed, empty it and run as root: rmdir {path}",
            "home": f"The home folder {path}. Check that it holds nothing you need, then run as root: rm -r {path}",
            "mail": f"The mailbox {path}. If it is empty, run as root: rm {path}",
            "sudo_file": f"This app's sudo rules. Run as root: rm {path}",
            "sudo_backup": f"An older sudo file that couldn't be put back. It is in {path}; move it back to its sudoers.d folder.",
            "archive": f"Files from an earlier interrupted setup, moved to {path}. Delete them if you don't need them.",
        }[kind])
    notes = f"\nSetup removed the new account {user} again." if "TNJ_REMOVED=account" in lines else ""
    if left:
        # The page appends its own sentence. Never let that run on from a command.
        notes += "\nStill on the host:\n- " + "\n- ".join(left) + "\nThen run Check setup again."
    if "TNJ_UNDO=done" in lines:
        return notes if left else notes + "\nNothing from this run is left on the host."
    if refused and platform in {"core", "scale"}:
        return notes
    # No report came back, so nothing is known about what the host kept.
    where = {
        "core": f"the user {user} in Accounts > Users",
        "scale": f"the SSH key and sudo commands of {user} in Credentials > Users",
    }.get(platform, f"the account {user}, its home folder and SSH key, and truenas-jbod-ui-{user} in /etc/sudoers.d")
    return f"{notes}\nSetup may have stopped halfway. Look on the host for {where}. Then run Check setup and set up the user again."
