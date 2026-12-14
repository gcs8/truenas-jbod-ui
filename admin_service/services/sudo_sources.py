"""Inspect direct sudo grants. Only unambiguous single-user fragments may move."""

import re


# Enumerate only files admitted by visudo in the two supported include dirs.
# Do not interpret shell text, arbitrary include graphs or aliases as ownership.
SCAN = r"""
scan_grants() {
    admin=0
    uid=$(id -u "$svc_user" 2>/dev/null || :)
    groups=
    if [ -n "$uid" ]; then
        groups=$(id -Gn "$svc_user")
        case " $groups " in *' sudo '*|*' wheel '*|*' admin '*) admin=1 ;; esac
        [ "$uid" != 0 ] || admin=1
    fi
    for file in /etc/sudoers /etc/sudoers.d/* /usr/local/etc/sudoers.d/*; do
        [ -f "$file" ] || continue
        case "${file##*/}" in *.*|*~) continue ;; esac
        display=$file
        case "$file" in *[![:print:]]*) display=$(printf '%s' "$file" | sed -n 'l 0' | tr -d '\n') ;; esac
        grep -Fxq "$file: parsed OK" "$policy_check" || continue
        summary=$(timeout 3 awk -v user="$svc_user" -v uid="$uid" -v groups="$groups" -v mode="$sudo_mode" '
            function record(spec,    i,n,parts,name,args) {
                sub(/^[^=]*=[ \t]*/, "", spec)
                gsub(/[ \t]*:[ \t]*[A-Za-z0-9_.-]+[ \t]*=[ \t]*/, ",", spec)
                gsub(/\{[0-9]+,[0-9]*\}/, "_", spec)
                gsub(/\\,/, "_", spec)
                n=split(spec,parts,/,/)
                for (i=1;i<=n;i++) {
                    name=parts[i]; sub(/^[ \t]*/, "", name)
                    sub(/^\([^)]*\)[ \t]*/, "", name)
                    while (sub(/^[A-Z_]+:[ \t]*/, "", name)) {}
                    if (name ~ /^ALL([ \t]|$)/) admin=1
                    sub(/^![ \t]*/, "", name)
                    args=name; sub(/^[^ \t]+[ \t]*/, "", args)
                    if (!length(args) || args ~ /\*/ || (args ~ /^\^.*\$$/ ? mode != "regex" : args ~ /[?\[]/)) unsafe=1
                    sub(/[ \t].*/, "", name)
                    if (name !~ /^\// && name != "ALL") name="other"
                    sub(/^.*\//, "", name)
                    if (name !~ /^[a-zA-Z0-9_+.-]+$/ || length(name)>64) name="other"
                    if (!seen[name]++ && ++count<=32) names=names (names ? "," : "") name
                }
            }
            /!/ { mixed=1 }
            /^[ \t]*#([^0-9]|$)/ { if ($0 ~ /^[ \t]*#include/) mixed=1; next }
            /\\$/ { mixed=1; sub(/\\$/, ""); carry=carry $0; next }
            { $0=carry $0; carry=""; sub(/^[ \t]+/, "") }
            /^$/ { next }
            {
                if ($1 != user || $2 !~ /^ALL=/) mixed=1
                gsub(/[ \t]*,[ \t]*/, ",")
                n=split($1,users,",")
                for (i=1;i<=n;i++) {
                    who=users[i]
                    if (who==user || (uid && who=="#" uid) || who=="ALL" ||
                        (who ~ /^%/ && index(" " groups " ", " " substr(who,2) " "))) {
                        if (who!=user) mixed=1
                        record($0); break
                    }
                }
            }
            END { if (names) print (admin ? "admin" : mixed ? "keep" : "single") ":" (unsafe ? "unsafe" : "review") ":" names }
        ' "$file") || exit 1
        [ -n "$summary" ] || continue
        case "$summary" in admin:*) admin=1 ;; *) [ "$file" != "$sudoers_path" ] || continue ;; esac
        action=keep
        if [ "${summary%%:*}" = single ] && [ "$file" != /etc/sudoers ] && [ ! -L "$file" ]; then
            action=eligible
            if [ "$remove_other" = 1 ]; then
                save_fragment "$file"
                action=removed
            fi
        fi
        printf 'TNJ_GRANT=%s:%s:%s\n' "$action" "$display" "${summary#*:}"
    done
    if [ "${admin:-0}" = 1 ]; then echo TNJ_BOOTSTRAP_REFUSAL=linux_admin >&2; exit 1; fi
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
    for stale in "$sudoers_dir"/.tnj.* "$sudoers_dir"/.jbod-policy.*; do
        [ -e "$stale" ] && [ "$stale" != "$policy_check" ] || continue
        case "${stale##*/}" in *[!a-zA-Z0-9_.-]*) continue ;; esac
        archive_dir
        mv "$stale" "$archive/"
        printf 'TNJ_RECOVERED=%s\n' "$stale"
    done
fi
"""

_GRANT = re.compile(
    r"TNJ_GRANT=(keep|eligible|removed):(/etc/sudoers|/(?:usr/local/)?etc/sudoers\.d/[ -\.0-~]{1,1024}):"
    r"(unsafe|review):([A-Za-z0-9_+.\-]{1,64}(?:,[A-Za-z0-9_+.\-]{1,64}){0,31})"
)


def grant_notes(stdout: str) -> str:
    notes = []
    for line in stdout.splitlines():
        if re.fullmatch(r"TNJ_ARCHIVE=/var/lib/truenas-jbod-ui/sudo-removed/\d{8}-\d{6}\.[A-Za-z0-9]{6}", line):
            notes.append("\nBackup directory: " + line.split("=", 1)[1])
        if re.fullmatch(r"TNJ_RECOVERED=/(?:usr/local/)?etc/sudoers\.d/\.(?:tnj|jbod-policy)\.[A-Za-z0-9_.-]{1,240}", line):
            notes.append("\nArchived interrupted setup: " + line.split("=", 1)[1])
        if match := _GRANT.fullmatch(line):
            action, path, risk, names = match.groups()
            label = {"keep": "Left for manual review", "eligible": "Other grant (removable)", "removed": "Removed"}[action]
            warning = " (unsafe or unrestricted arguments)" if risk == "unsafe" else ""
            notes.append(f"\n{label}: {path}: {names}{warning}")
    return "".join(notes)