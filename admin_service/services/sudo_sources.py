"""Inspect direct sudo grants. Only unambiguous single-user fragments may move."""

import re


# Sudo decides which rules apply. The source scan below never decides whether
# an account is privileged. Both paths project only bounded executable names.
_DISPLAY = r"""
BEGIN {
    n=split(patterns, rules, /\n/)
    for (i=1;i<=n;i++) {
        gsub(/,/, "\034", rules[i]); known[rules[i]]=1
    }
}
function commands(spec,    i,n,parts,name,args,risky,negative) {
    sub(/^[ \t]*\([^)]*\)[ \t]*/, "", spec)
    # Protect managed regex commas in both sudoers and expanded sudo -l form.
    gsub(/\\,/, "\034", spec)
    gsub(/\{0,2\}/, "{0\0342}", spec)
    gsub(/\{[0-9]+,[0-9]*\}/, "{interval}", spec)
    gsub(/\(,\[/, "(\034[", spec)
    # Protect commas inside later runas lists before splitting compact lists.
    gsub(/,[ \t]*\([^)]*\)/, ", ()", spec)
    n=split(spec,parts,/,[ \t]*/)
    for (i=1;i<=n;i++) {
        name=parts[i]; sub(/^[ \t]*/, "", name)
        sub(/^\([^)]*\)[ \t]*/, "", name)
        while (match(name, /^([A-Z_]+:|[A-Z_]+=[^ \t]+)[ \t]*/)) {
            if (index(name,"SETENV:")==1) setenv=1
            name=substr(name,RLENGTH+1)
        }
        sub(/^sha(224|256|384|512):[^ \t]+[ \t]+/, "", name)
        negative=0
        while (sub(/^![ \t]*/, "", name)) negative=!negative
        args=name; sub(/^[^ \t]+[ \t]*/, "", args)
        risky=(!length(args) || (args ~ /^\^.*\$$/ ? (mode != "regex" || !(name in known)) : args ~ /[*?\[]/))
        sub(/[ \t].*/, "", name)
        if (!negative && (name == "ALL" || name ~ /^\^/ || (name ~ /^\// && name ~ /\/$|[*?\[]/))) admin=1
        if (name !~ /^\// && name != "ALL") name="other"
        sub(/^.*\//, "", name)
        if (name !~ /^[a-zA-Z0-9_+.-]+$/ || length(name)>64) name="other"
        if (negative) {
            if (!excluded[name]++ && ++exclusions<=32) denies=denies (length(denies) ? "," : "") name
            continue
        }
        if (risky && !warned[name]++ && ++risks<=32) unsafe=unsafe (length(unsafe) ? "," : "") name
        if (!seen[name]++ && ++count<=32) names=names (length(names) ? "," : "") name
    }
}
function summary(    result) {
    if (!length(names) && !length(denies)) return "review:other"
    result=(length(unsafe) ? "unsafe:" names ":" unsafe : "review:" names)
    return result (length(denies) ? ":deny=" denies : "")
}
"""

EFFECTIVE = r"""
listing_failed() { echo TNJ_BOOTSTRAP_REFUSAL=sudo_listing_failed >&2; exit 1; }
require_dedicated() {
    if [ "$admin" = 1 ]; then
        [ -z "$new" ] || echo "TNJ_NEW_ADMIN=${admin_group:-rule}"
        echo "TNJ_EFFECTIVE=$effective"; echo TNJ_BOOTSTRAP_REFUSAL=linux_admin >&2; exit 1
    fi
}
effective_grants() {
    uid=$(id -u "$svc_user" 2>/dev/null || :)
    groups=$(id -Gn "$svc_user" 2>/dev/null || :)
    gids=$(id -G "$svc_user" 2>/dev/null || :)
    admin=0; has_setenv=0; effective=none; new=; admin_group=
    # sudo cannot list an account that does not exist yet. Look at the groups it would get.
    if [ "${account:-}" = create ]; then new=1; effective=; planned_groups; else [ -n "$uid" ] || listing_failed; fi
    for name in sudo wheel admin; do
        case " $groups " in *" $name "*) admin=1; admin_group=$name ;; esac
    done
    [ -z "$new" ] || return 0
    [ "$uid" != 0 ] || admin=1
    if ! command -v sudo >/dev/null; then [ ! -e /etc/sudoers ] || listing_failed; return 0; fi
    listing=$(timeout 10 sudo -l -U "$svc_user" 2>/dev/null) || listing_failed
    effective=$(printf '%s\n' "$listing" | awk -v mode="$sudo_mode" -v patterns="${managed_patterns:-}" '
""" + _DISPLAY + r"""
        { sub(/\r$/, "") }
        /^User .* is not allowed to run sudo on / { denied=1; next }
        /^User .* may run the following commands on / { active=1; next }
        active && NF {
            # Sudo prints names, paths and arguments unescaped, so commands cannot be split reliably.
            # Any ALL outside the leading run-as list means full access, even a literal argument.
            sub(/^[ \t]*\([^)]*\)[ \t]*/, "")
            if ($0 ~ /(^|[ \t,])ALL([ \t,]|$)/) { admin=1; $0="ALL" }
            commands($0)
        }
        END {
            if (length(names) || length(denies)) print (admin ? "admin:" : setenv ? "setenv:" : "") summary()
            else if (denied) print "none"
            else exit 1
        }
    ') || listing_failed
    case "$effective" in
        admin:*) admin=1; effective=${effective#*:} ;;
        setenv:*) has_setenv=1; effective=${effective#*:} ;;
    esac
}
"""

SCAN = EFFECTIVE + r"""
scan_grants() {
    effective_grants
    for file in /etc/sudoers /etc/sudoers.d/* /usr/local/etc/sudoers.d/*; do
        [ -f "$file" ] || continue
        case "${file##*/}" in *.*|*~) continue ;; esac
        managed=0
        if [ "$file" = "$sudoers_path" ] || { [ -z "$sudoers_dir" ] && [ "${file##*/}" = "truenas-jbod-ui-$svc_user" ]; }; then
            # Key-only preflight selects no target. During install the selected file is about to be replaced.
            if [ -n "${temp_sudoers_path:-}" ]; then continue; fi
            managed=1
        fi
        display=$file
        case "$file" in *[![:print:]]*) display=$(printf '%s' "$file" | sed -n 'l 0' | tr -d '\n') ;; esac
        grep -Fxq "$file: parsed OK" "$policy_check" || continue
        summary=$(timeout 3 awk -v managed="$managed" -v user="$svc_user" -v uid="$uid" -v groups="$groups" -v gids="$gids" -v new="$new" -v mode="$sudo_mode" -v patterns="${managed_patterns:-}" '
""" + _DISPLAY + r"""
            # May this line refuse a new account? Only if all of it is plain: one user field that is the
            # account, its group or ALL, then every host, then commands. The rest is a note, and setup asks sudo.
            function applies(line) {
                if (!new || pieces || line !~ /^[ \t]*[^ \t]+[ \t]+ALL[ \t]*=/) return 0
                if ($1 != user && $1 != "ALL" && !($1 ~ /^%#[0-9]+$/ && index(" " gids " ", " " substr($1,3) " ")) &&
                    !($1 ~ /^%[A-Za-z0-9_.-]+$/ && index(" " groups " ", " " substr($1,2) " "))) return 0
                sub(/^[^=]*=/, ",", line)
                gsub(/,[ \t]*\([A-Za-z0-9_.%, \t:!-]*\)/, ",", line)
                while (gsub(/,[ \t]*[A-Z]+:/, ",", line)) continue
                return line !~ /[^A-Za-z0-9_.\/*!, \t-]/
            }
            function review(spec,line) { admin=0; commands(spec); if (admin && applies(line)) certain=1 }
            function rejection(spec,    n,words,i,arg) {
                if (spec ~ /^[ \t]*Defaults/) return "defaults"
                if (index(spec,prefix)!=1) return "prefix"
                spec=substr(spec,length(prefix)+1)
                if (spec !~ /^\/[A-Za-z0-9_.+\/-]+([ \t]|$)/) return "command"
                if (spec ~ /[^[:print:]\t]/) return "control"
                n=split(spec,words,/[ \t]+/)
                for (i=2;i<=n;i++) {
                    arg=words[i]
                    if (arg ~ /,/) return "comma"
                    if (arg ~ /:/) return "colon"
                    if (arg ~ /!/) return "negation"
                    if (arg ~ /[()]/) return "paren"
                    if (arg ~ /#/) return "comment"
                    if (arg ~ /=/ && arg ~ /["\047]/) return "quoted"
                    if (arg ~ /^(--[a-zA-Z0-9][a-zA-Z0-9_-]*|-[a-zA-Z0-9])\\?=[^=\\]+$/) continue
                    if (arg ~ /\\([^=]|$)/) return "escape"
                    if (arg ~ /=/) return "equals"
                    if (arg ~ /\\/) return "escape"
                }
                return ""
            }
            function inspect(line,    reason,relevant,spec) {
                $0=line
                if ($0 == "Defaults:" user " !requiretty") { mentioned=1; return }
                if (managed && index($0,prefix)==1 && substr($0,length(prefix)+1) ~ /^JBODMAP_(LINUX|QUANTASTOR)_CMDS$/) {
                    mentioned=1; return
                }
                if (managed && sub(/^Cmnd_Alias JBODMAP_(LINUX|QUANTASTOR)_CMDS = /, "")) {
                    commands($0); return
                }
                reason=rejection($0)
                if (!reason) {
                    grant=1; mentioned=1; review(substr($0,length(prefix)+1), line); return
                }
                if (!complex) complex=reason
                relevant=0
                if ($0 ~ ("(^|[ \t:,=!])" user "([ \t,]|$)") || (uid && $1=="#" uid) || (new && $1=="ALL") ||
                    ($1 ~ /^%#/ && index(" " gids " ", " " substr($1,3) " ")) ||
                    ($1 ~ /^%/ && index(" " groups " ", " " substr($1,2) " "))) {
                    mentioned=1; relevant=1
                }
                spec=$0
                if (relevant && sub(/^[^=]*=[ \t]*/, "", spec)) review(spec, line)
            }
            function flush() {
                if (overflow) mentioned=1
                else inspect(joined)
                joined=""; pieces=0; overflow=0; joining=0
            }
            BEGIN { prefix=user " ALL=(root) NOPASSWD: " }
            { sub(/\r$/, "") }
            /^[ \t]*$/ || (/^[ \t]*#/ && !/^[ \t]*#(include|[+-]?[0-9])/) {
                if (joining) flush()
                next
            }
            {
                # Join only for display. Every non-comment continuation makes
                # the entire file ineligible, even when the joined rule is simple.
                more=sub(/\\$/, "")
                if (!more && !joining) { inspect($0); next }
                if (!complex) complex="continuation"
                if (++pieces>64 || length(joined)+length($0)>16384) overflow=1
                if (!overflow) joined=joined $0
                joining=more
                if (!more) flush()
            }
            END {
                if (joining) flush()
                if (mentioned) print (certain ? "admin " : "") (grant && !complex ? "single" : "complex_" (complex ? complex : "missing")) ":" summary()
            }
        ' "$file") || exit 1
        [ -n "$summary" ] || continue
        case "$summary" in 'admin '*) admin=1; summary=${summary#admin } ;; esac
        action=${summary%%:*}
        if [ "$managed" = 1 ]; then
            case "$summary" in *:unsafe:*) action=managed ;; *) continue ;; esac
        elif [ "$file" = /etc/sudoers ]; then action=root
        elif [ -L "$file" ] || [ "$(stat -c %h "$file")" != 1 ]; then action=link
        elif [ "$action" = single ] && [ "$has_setenv" = 1 ]; then
            # Removing a later grant can expose an earlier SETENV override.
            action=complex_setenv
        elif [ "$action" = single ]; then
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
        make_dirs "$root"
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
    trap '' HUP INT TERM PIPE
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
        rmdir "$folder" 2>/dev/null || [ "$committed" = 1 ] || echo "TNJ_LEFT=sudo_backup:$folder"
    done
    if [ "$committed" = 0 ]; then
        if [ -n "$archive" ] && ! rmdir "$archive" 2>/dev/null; then echo "TNJ_LEFT=archive:$archive"; fi
        undo_setup
    fi
    set -e
}
trap finish_policy EXIT
trap 'exit 1' HUP INT TERM PIPE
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

_REASONS = {
    "setenv": "sudo lists SETENV; removing a later rule could restore it",
    "prefix": "expected only this user with ALL=(root) NOPASSWD:",
    "defaults": "unsupported Defaults setting",
    "continuation": "continued policy line",
    "missing": "no command grant",
    "command": "expected one absolute command path",
    "control": "argument contains a control character",
    "comma": "argument contains ,",
    "colon": "argument contains :",
    "negation": "argument contains !",
    "paren": "argument contains parentheses",
    "comment": "argument contains #",
    "escape": "unsupported backslash escape",
    "quoted": "expected an unquoted option value",
    "equals": "expected an option with a nonempty value after =",
}
_NAMES = r"[A-Za-z0-9_+.\-]{1,64}(?:,[A-Za-z0-9_+.\-]{1,64}){0,31}"
_SUMMARY = rf"(?:review:({_NAMES}|(?=:deny=))|unsafe:({_NAMES}):({_NAMES}))(?::deny=({_NAMES}))?"
_GRANT = re.compile(
    rf"TNJ_GRANT=(root|link|managed|complex_(?:{'|'.join(_REASONS)})|eligible|removed):"
    r"(/etc/sudoers|/(?:usr/local/)?etc/sudoers\.d/[ -\.0-~]{1,1024}):" + _SUMMARY
)


def has_removable_grants(stdout: str) -> bool:
    return any(match and match[1] == "eligible" for match in map(_GRANT.fullmatch, stdout.splitlines()))


def has_grant_warning(stdout: str) -> bool:
    return any(
        line.startswith("TNJ_EFFECTIVE=unsafe:") or (line.startswith("TNJ_GRANT=") and not line.startswith("TNJ_GRANT=removed:"))
        for line in stdout.splitlines()
    )


def grant_notes(stdout: str, *, after_setup: bool = False) -> str:
    effective = "Effective sudo commands after setup: " if after_setup else "Effective sudo commands: "
    notes = []
    sources: dict[str, list[str]] = {}
    for line in stdout.splitlines():
        if re.fullmatch(r"TNJ_ARCHIVE=/var/lib/truenas-jbod-ui/sudo-removed/\d{8}-\d{6}\.[A-Za-z0-9]{6}", line):
            notes.append("\nBackup directory: " + line.split("=", 1)[1])
        if re.fullmatch(r"TNJ_RECOVERED=/(?:usr/local/)?etc/sudoers\.d/\.(?:tnj|jbod-policy|jbod-new)\.[A-Za-z0-9_.-]{1,240}", line):
            notes.append("\nArchived interrupted setup: " + line.split("=", 1)[1])
        if line == "TNJ_EFFECTIVE=none":
            notes.append("\n" + effective + "none")
        if match := _GRANT.fullmatch(line):
            action, path, review, names, unsafe, denies = match.groups()
            if action.startswith("complex_"):
                label = f"Left for manual review ({_REASONS[action.removeprefix('complex_')]})"
            else:
                label = {"root": "Left for manual review (root policy)", "link": "Left for manual review (linked file)",
                         "eligible": "Other grant (removable)", "removed": "Removed", "managed": "Managed policy"}[action]
            if unsafe and action != "removed":
                for name in unsafe.split(","):
                    sources.setdefault(name, []).append(path)
            warning = f" (unsafe or unrestricted arguments: {unsafe})" if unsafe else ""
            commands = review or names
            if denies:
                commands = f"{commands}; deny rule: {denies}" if commands else f"deny rule: {denies}"
            notes.append(f"\n{label}: {path}: {commands}{warning}")
        if match := re.fullmatch("TNJ_EFFECTIVE=" + _SUMMARY, line):
            review, names, unsafe, denies = match.groups()
            notes.append("\n" + effective + (review or names or "none"))
            if denies:
                notes.append(f"\nSudo deny rules: {denies}")
            # sudo -l expands aliases and omits provenance. Only correlate unsafe
            # names in surviving, directly visible files, never infer from safe grants.
            for name in unsafe.split(",") if unsafe else ():
                paths = sources.get(name)
                origin = ", ".join(paths) + " (possible source)" if paths else "source unknown"
                notes.append(f"\nUnsafe or unrestricted arguments for {name}: {origin}")
    return "".join(notes)
