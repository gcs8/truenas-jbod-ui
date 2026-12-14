"""Inspect direct sudo grants. Only unambiguous single-user fragments may move."""

import re


# Sudo decides which rules apply. The source scan below never decides whether
# an account is privileged. Both paths project only bounded executable names.
_DISPLAY = r"""
function commands(spec,    i,n,parts,name,args) {
    sub(/^[ \t]*\([^)]*\)[ \t]*/, "", spec)
    gsub(/\\,|\{[0-9]+,[0-9]*\}/, "_", spec)
    n=split(spec,parts,/,[ \t]+/)
    for (i=1;i<=n;i++) {
        name=parts[i]; sub(/^[ \t]*/, "", name)
        while (sub(/^([A-Z_]+:|[A-Z_]+=[^ \t]+)[ \t]*/, "", name)) {}
        sub(/^![ \t]*/, "", name)
        args=name; sub(/^[^ \t]+[ \t]*/, "", args)
        if (!length(args) || (args ~ /^\^.*\$$/ ? (mode != "regex" || args ~ /\.[*+]/) : args ~ /[*?\[]/)) unsafe=1
        sub(/[ \t].*/, "", name)
        if (name !~ /^\// && name != "ALL") name="other"
        sub(/^.*\//, "", name)
        if (name !~ /^[a-zA-Z0-9_+.-]+$/ || length(name)>64) name="other"
        if (!seen[name]++ && ++count<=32) names=names (names ? "," : "") name
    }
}
function summary() { return (unsafe ? "unsafe" : "review") ":" (names ? names : "other") }
"""

EFFECTIVE = r"""
listing_failed() { echo TNJ_BOOTSTRAP_REFUSAL=sudo_listing_failed >&2; exit 1; }
require_dedicated() {
    if [ "$admin" = 1 ]; then
        echo "TNJ_EFFECTIVE=$effective"; echo TNJ_BOOTSTRAP_REFUSAL=linux_admin >&2; exit 1
    fi
}
effective_grants() {
    uid=$(id -u "$svc_user" 2>/dev/null || :)
    groups=$(id -Gn "$svc_user" 2>/dev/null || :)
    gids=$(id -G "$svc_user" 2>/dev/null || :)
    admin=0; effective=none
    [ "${account:-}" != create ] || return 0
    [ -n "$uid" ] || listing_failed
    case " $groups " in *' sudo '*|*' wheel '*|*' admin '*) admin=1 ;; esac
    [ "$uid" != 0 ] || admin=1
    if ! command -v sudo >/dev/null; then [ ! -e /etc/sudoers ] || listing_failed; return 0; fi
    listing=$(timeout 10 sudo -l -U "$svc_user" 2>/dev/null) || listing_failed
    effective=$(printf '%s\n' "$listing" | awk -v mode="$sudo_mode" '
""" + _DISPLAY + r"""
        { sub(/\r$/, "") }
        /^User .* is not allowed to run sudo on / { denied=1; next }
        /^User .* may run the following commands on / { active=1; next }
        active && NF {
            sub(/^[ \t]*\([^)]*\)[ \t]*/, "")
            if ($0 ~ /(^|[ \t,])ALL([ \t,]|$)/) admin=1
            commands($0)
        }
        END {
            if (admin) print "admin"
            else if (names) print summary()
            else if (denied) print "none"
            else exit 1
        }
    ') || listing_failed
    if [ "$effective" = admin ]; then effective=unsafe:ALL; admin=1; fi
}
"""

SCAN = EFFECTIVE + r"""
scan_grants() {
    effective_grants
    for file in /etc/sudoers /etc/sudoers.d/* /usr/local/etc/sudoers.d/*; do
        [ -f "$file" ] || continue
        case "${file##*/}" in *.*|*~|"truenas-jbod-ui-$svc_user") continue ;; esac
        display=$file
        case "$file" in *[![:print:]]*) display=$(printf '%s' "$file" | sed -n 'l 0' | tr -d '\n') ;; esac
        grep -Fxq "$file: parsed OK" "$policy_check" || continue
        summary=$(timeout 3 awk -v user="$svc_user" -v uid="$uid" -v groups="$groups" -v gids="$gids" -v mode="$sudo_mode" '
""" + _DISPLAY + r"""
            BEGIN { prefix=user " ALL=(root) NOPASSWD: " }
            { sub(/\r$/, "") }
            /^[ \t]*$/ || (/^[ \t]*#([^0-9]|$)/ && !/^[ \t]*#include/) { next }
            $0 == "Defaults:" user " !requiretty" { mentioned=1; next }
            index($0,prefix)==1 && substr($0,length(prefix)+1) ~ /^\/[A-Za-z0-9_.+\/-]+([ \t]+[^,:=!()\\#\r]+)?$/ {
                grant=1; mentioned=1; commands(substr($0,length(prefix)+1)); next
            }
            {
                complex=1
                relevant=continuation
                if ($0 ~ ("(^|[ \t:,=!])" user "([ \t,]|$)") || (uid && $1=="#" uid) ||
                    ($1 ~ /^%#/ && index(" " gids " ", " " substr($1,3) " ")) ||
                    ($1 ~ /^%/ && index(" " groups " ", " " substr($1,2) " "))) {
                    mentioned=1; relevant=1
                }
                continuation=(relevant && /\\$/)
                if (relevant && sub(/^[^=]*=[ \t]*/, "")) commands($0)
            }
            END { if (mentioned) print (grant && !complex ? "single" : "complex") ":" summary() }
        ' "$file") || exit 1
        [ -n "$summary" ] || continue
        action=complex
        if [ "$file" = /etc/sudoers ]; then action=root
        elif [ -L "$file" ] || [ "$(stat -c %h "$file")" != 1 ]; then action=link
        elif [ "${summary%%:*}" = single ]; then
            action=eligible
            if [ "$remove_other" = 1 ] && [ "$admin" = 0 ]; then save_fragment "$file"; action=removed; fi
        fi
        printf 'TNJ_GRANT=%s:%s:%s\n' "$action" "$display" "${summary#*:}"
    done
    require_dedicated
}
"""

# Only generated directory names enter the rollback list. Never split the
# original file names. A failed restore leaves the private backup intact.
TRANSACTION = r"""
backups=
archive=
committed=0
archive_dir() {
    if [ -z "$archive" ]; then
        root=/var/lib/truenas-jbod-ui/sudo-removed
        install -d -m 700 "$root"
        archive=$(mktemp -d "$root/$(date +%Y%m%d-%H%M%S).XXXXXX")
        printf 'TNJ_ARCHIVE=%s\n' "$archive"
    fi
}
save_fragment() {
    if [ "$1" = "$sudoers_path" ]; then
        backup=$(mktemp -d "$sudoers_dir/.tnj.XXXXXX")
    else
        archive_dir
        case "$1" in /usr/local/etc/*) source=local ;; *) source=etc ;; esac
        backup=$(mktemp -d "$archive/$source.XXXXXX")
    fi
    backups="$backup $backups"
    mv "$1" "$backup/"
}
finish_policy() {
    set +e
    rm -f "$temp_sudoers_path" "$policy_check"
    for folder in $backups; do
        case "$folder" in
            "$archive"/local.*) dest=/usr/local/etc/sudoers.d ;;
            "$archive"/etc.*) dest=/etc/sudoers.d ;;
            *) dest=$sudoers_dir ;;
        esac
        for saved in "$folder"/*; do
            [ -e "$saved" ] || [ -L "$saved" ] || continue
            if [ "$committed" = 0 ]; then mv -f "$saved" "$dest/"
            elif [ "${folder%/*}" = "$sudoers_dir" ]; then rm -f "$saved"; fi
        done
        rmdir "$folder" 2>/dev/null
    done
    if [ -n "$archive" ] && [ "$committed" = 0 ]; then rmdir "$archive" 2>/dev/null; fi
    set -e
}
trap finish_policy EXIT
trap 'exit 1' HUP INT TERM
if [ "$remove_other" = 1 ]; then
    for stale in "$sudoers_dir"/.tnj.* "$sudoers_dir"/.jbod-policy.* "$sudoers_dir"/.jbod-new.*; do
        [ -e "$stale" ] && [ "$stale" != "$policy_check" ] && [ "$stale" != "$temp_sudoers_path" ] || continue
        case "${stale##*/}" in *[!a-zA-Z0-9_.-]*) continue ;; esac
        archive_dir
        mv "$stale" "$archive/"
        printf 'TNJ_RECOVERED=%s\n' "$stale"
    done
fi
"""

_GRANT = re.compile(
    r"TNJ_GRANT=(root|link|complex|eligible|removed):(/etc/sudoers|/(?:usr/local/)?etc/sudoers\.d/[ -\.0-~]{1,1024}):"
    r"(unsafe|review):([A-Za-z0-9_+.\-]{1,64}(?:,[A-Za-z0-9_+.\-]{1,64}){0,31})"
)


def grant_notes(stdout: str) -> str:
    notes = []
    for line in stdout.splitlines():
        if re.fullmatch(r"TNJ_ARCHIVE=/var/lib/truenas-jbod-ui/sudo-removed/\d{8}-\d{6}\.[A-Za-z0-9]{6}", line):
            notes.append("\nBackup directory: " + line.split("=", 1)[1])
        if re.fullmatch(r"TNJ_RECOVERED=/(?:usr/local/)?etc/sudoers\.d/\.(?:tnj|jbod-policy|jbod-new)\.[A-Za-z0-9_.-]{1,240}", line):
            notes.append("\nArchived interrupted setup: " + line.split("=", 1)[1])
        if line == "TNJ_EFFECTIVE=none":
            notes.append("\nEffective sudo commands: none")
        if match := re.fullmatch(r"TNJ_EFFECTIVE=(unsafe|review):([A-Za-z0-9_+.\-]{1,64}(?:,[A-Za-z0-9_+.\-]{1,64}){0,31})", line):
            notes.append("\nEffective sudo commands: " + match[2] + (" (unsafe or unrestricted arguments)" if match[1] == "unsafe" else ""))
        if match := _GRANT.fullmatch(line):
            action, path, risk, names = match.groups()
            label = {"root": "Left for manual review (root policy)", "link": "Left for manual review (linked file)",
                     "complex": "Left for manual review (not a simple single-user fragment)",
                     "eligible": "Other grant (removable)", "removed": "Removed"}[action]
            warning = " (unsafe or unrestricted arguments)" if risk == "unsafe" else ""
            notes.append(f"\n{label}: {path}: {names}{warning}")
    return "".join(notes)