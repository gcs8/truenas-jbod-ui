"""Inspect direct sudo grants. Only unambiguous single-user fragments may move."""

import re


# Enumerate only files admitted by visudo in the two supported include dirs.
# Do not interpret shell text, arbitrary include graphs or aliases as ownership.
SCAN = r"""
scan_grants() {
    for file in /etc/sudoers /etc/sudoers.d/* /usr/local/etc/sudoers.d/*; do
        [ -f "$file" ] && [ "$file" != "$sudoers_path" ] || continue
        case "${file##*/}" in *[!a-zA-Z0-9_-]*) continue ;; esac
        grep -Fxq "$file: parsed OK" "$policy_check" || continue
        summary=$(timeout 3 awk -v user="$svc_user" '
            function record(spec,    i,n,parts,name,args) {
                sub(/^[^=]*=[ \t]*/, "", spec)
                sub(/^\([^)]*\)[ \t]*/, "", spec)
                gsub(/\\,/, "_", spec)
                n=split(spec,parts,/,/)
                for (i=1;i<=n;i++) {
                    name=parts[i]; sub(/^[ \t]*/, "", name)
                    sub(/^(NO)?PASSWD:[ \t]*/, "", name)
                    args=name; sub(/^[^ \t]+[ \t]*/, "", args)
                    if (args !~ /^\^.*\$$/ && args ~ /[*?\[]/) unsafe=1
                    sub(/[ \t].*/, "", name)
                    if (name !~ /^\// && name != "ALL") name="other"
                    sub(/^.*\//, "", name)
                    if (name !~ /^[a-zA-Z0-9_+.-]+$/ || length(name)>64) name="other"
                    if (!seen[name]++ && ++count<=32) names=names (names ? "," : "") name
                }
            }
            /\\$/ { mixed=1; sub(/\\$/, ""); carry=carry $0; next }
            { $0=carry $0; carry=""; sub(/^[ \t]+/, "") }
            /^$/ || /^#([ \t]|$)/ { next }
            $1 == "Defaults:" user && $2 == "!requiretty" && NF==2 { next }
            {
                if ($1 != user || $2 !~ /^ALL=/) mixed=1
                if ($1 == user || $0 ~ ("^([^ \t,]+[ \t]*,[ \t]*)+" user "([, \t]|$)")) record($0)
            }
            END { if (names) print (mixed ? "keep" : "single") ":" (unsafe ? "unsafe" : "review") ":" names }
        ' "$file") || exit 1
        [ -n "$summary" ] || continue
        action=keep
        if [ "${summary%%:*}" = single ] && [ "$file" != /etc/sudoers ] && [ ! -L "$file" ]; then
            action=eligible
            if [ "$remove_other" = 1 ]; then
                save_fragment "$file"
                action=removed
            fi
        fi
        printf 'TNJ_GRANT=%s:%s:%s\n' "$action" "$file" "${summary#*:}"
    done
}
"""

# Backups stay on the same filesystem, hidden from includedir. Restore the
# previous managed policy too if the final validation or inclusion check fails.
TRANSACTION = r"""
backups=
committed=0
save_fragment() {
    backup=$(mktemp -d "${1%/*}/.tnj.XXXXXX")
    backups="$backup/${1##*/} $backups"
    mv "$1" "$backup/"
}
finish_policy() {
    rm -f "$temp_sudoers_path" "$policy_check"
    for saved in $backups; do
        folder=${saved%/*}
        if [ "$committed" = 1 ]; then rm -f "$saved"
        elif [ -f "$saved" ]; then mv -f "$saved" "${folder%/*}/${saved##*/}"
        fi
        rmdir "$folder"
    done
}
trap finish_policy EXIT
trap 'exit 1' HUP INT TERM
"""

_GRANT = re.compile(
    r"TNJ_GRANT=(keep|eligible|removed):(/etc/sudoers|/(?:usr/local/)?etc/sudoers\.d/[A-Za-z0-9_-]{1,255}):"
    r"(unsafe|review):([A-Za-z0-9_+.\-]{1,64}(?:,[A-Za-z0-9_+.\-]{1,64}){0,31})"
)


def grant_notes(stdout: str) -> str:
    notes = []
    for line in stdout.splitlines():
        if match := _GRANT.fullmatch(line):
            action, path, risk, names = match.groups()
            label = {"keep": "Left for manual review", "eligible": "Other grant (removable)", "removed": "Removed"}[action]
            warning = " (unsafe wildcard arguments)" if risk == "unsafe" else ""
            notes.append(f"\n{label}: {path}: {names}{warning}")
    return "".join(notes)
