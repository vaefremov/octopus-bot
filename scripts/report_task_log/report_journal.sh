#!/usr/bin/env bash

# report_journal.sh
# Reports new journal lines for one or more systemd units, or for one or more
# syslog identifiers, since the last run.
# Journal counterpart of report_task_log.sh, for tasks whose output goes to
# journald instead of a file (diserv production since 2026-11-21).
# Usage: ./report_journal.sh <unit> [<unit> ...]
#        ./report_journal.sh -t <identifier> [-t <identifier> ...]
#
# State is a journal cursor per task, kept in $REPORT_LOG_STATE_DIR, so a run
# reports exactly the entries after the previous one: no duplicated boundary
# line, no dependence on timestamps. The first run records the current position
# and prints nothing, so switching a task over does not replay its history.
# If the journal has been rotated or the machine rebooted, an old cursor fails
# to seek: a warning goes to stderr and the task restarts from now.
# The state file name comes from the whole argument string, so each task
# (each distinct args string) keeps its own cursor.

set -uo pipefail

readonly LOCK_FD=200
readonly SCRIPT_NAME=$(basename "$0")
readonly STATE_DIR="${REPORT_LOG_STATE_DIR:-/tmp/report_task_log_state}"
# The overlay scrollback is not in journalctl's default view of other tasks
readonly JOURNALCTL_OPTS=(-o short-iso --no-pager)

usage() {
    cat >&2 <<EOF
Usage: $SCRIPT_NAME <unit> [<unit> ...]
       $SCRIPT_NAME -t <identifier> [-t <identifier> ...]

Reports journal lines that are new since the last run, for the given systemd
units or for the given syslog identifiers (journalctl -t, e.g. lines written
with 'logger -t <identifier>'). Units and identifiers cannot be mixed.
Arguments may also be passed as one string: "$SCRIPT_NAME 'a b'".

Environment Variables:
  REPORT_LOG_STATE_DIR    Directory to store state files (default: /tmp/report_task_log_state)
EOF
    exit 1
}

[ $# -ge 1 ] || { echo "Error: Missing required argument: unit name or -t <identifier>" >&2; usage; }
[ -n "$1" ] || usage

# Accept both `a b` and `"a b"` from the bot's args string
read -r -a WORDS <<< "$*"
[ ${#WORDS[@]} -ge 1 ] || usage

UNITS=()
IDENTS=()
i=0
while [ $i -lt ${#WORDS[@]} ]; do
    w=${WORDS[$i]}
    case "$w" in
        -t)
            i=$((i + 1))
            [ $i -lt ${#WORDS[@]} ] || { echo "Error: -t needs an identifier" >&2; usage; }
            IDENTS+=("${WORDS[$i]}")
            ;;
        -*)
            echo "Error: unknown option: $w" >&2
            usage
            ;;
        *)
            UNITS+=("$w")
            ;;
    esac
    i=$((i + 1))
done
if [ ${#UNITS[@]} -gt 0 ] && [ ${#IDENTS[@]} -gt 0 ]; then
    echo "Error: give either units or -t identifiers, not both" >&2
    usage
fi

for u in "${UNITS[@]}"; do
    if ! systemctl cat "$u" >/dev/null 2>&1; then
        echo "Error: no such unit: $u" >&2
        exit 1
    fi
done
for t in "${IDENTS[@]}"; do
    if [[ ! "$t" =~ ^[A-Za-z0-9._@-]+$ ]]; then
        echo "Error: invalid identifier: $t" >&2
        exit 1
    fi
done

# An identifier may have no entries for weeks (rollback notices), so the
# "no entries visible" check below cannot catch a process without the journal
# group. Check the group itself: without it journalctl silently shows only the
# user's own journal, and root's lines never arrive.
if [ ${#IDENTS[@]} -gt 0 ] && [ "$(id -u)" -ne 0 ]; then
    case " $(id -Gn) " in
        *" systemd-journal "* | *" adm "* | *" wheel "*) ;;
        *)
            echo "Error: this process cannot read the system journal for -t ${IDENTS[*]} - start it in the systemd-journal group, e.g. with sg systemd-journal (groups: $(id -Gn))" >&2
            exit 1
            ;;
    esac
fi

mkdir -p "$STATE_DIR"
readonly STATE_NAME=$(printf 'journal_%s' "$*" | sed 's/[^a-zA-Z0-9._-]/_/g')
readonly STATE_FILE="$STATE_DIR/${STATE_NAME}.state"
readonly LOCK_FILE="$STATE_DIR/${STATE_NAME}.lock"

cleanup() {
    flock -u $LOCK_FD 2>/dev/null || true
    eval "exec $LOCK_FD>&-" 2>/dev/null || true
}
trap cleanup EXIT INT TERM

eval "exec $LOCK_FD>\"$LOCK_FILE\""
if ! flock -n $LOCK_FD; then
    echo "Error: Another instance is already running for this task" >&2
    exit 1
fi

jargs=()
for u in "${UNITS[@]}"; do jargs+=(-u "$u"); done
for t in "${IDENTS[@]}"; do jargs+=(-t "$t"); done

# Cursor of the newest entry right now (empty when the units have no entries yet)
current_cursor() {
    local cur
    cur=$(journalctl "${jargs[@]}" -n 1 --show-cursor 2>/dev/null | sed -n 's/^-- cursor: //p' | tail -1)
    if [ -z "$cur" ] && [ ${#IDENTS[@]} -gt 0 ]; then
        # No entries for the identifier yet: start at the newest entry of the
        # whole journal. --after-cursor with -t then returns the first
        # matching entry written after it.
        cur=$(journalctl -n 1 --show-cursor 2>/dev/null | sed -n 's/^-- cursor: //p' | tail -1)
    fi
    printf '%s\n' "$cur"
}

if [[ -f "$STATE_FILE" ]]; then
    CURSOR=$(cat "$STATE_FILE" 2>/dev/null || true)
else
    CURSOR=""
fi

if [[ -z "$CURSOR" ]]; then
    # First run (or a reset): start at the end, print nothing
    cur=$(current_cursor)
    if [ -n "$cur" ]; then
        echo "$cur" > "$STATE_FILE"
    else
        # Units exist (checked above) but show no entries: almost always a
        # process without the systemd-journal (or adm) group, e.g. one started
        # from a tmux server older than the group membership. journalctl then
        # shows only the user's own journal, silently.
        echo "Error: no journal entries visible for ${UNITS[*]}${IDENTS[*]} - is this process in the systemd-journal group? (groups: $(id -Gn))" >&2
        exit 1
    fi
    exit 0
fi

# Everything after the stored cursor. stderr stays out of the task output: it
# carries journalctl's own notes ("-- No entries --"), which must not reach the
# chat. A failed seek is a rotated journal or a reboot: say so once on stderr
# and restart from the current position.
ERR=$(mktemp)
if ! OUTPUT=$(journalctl "${jargs[@]}" --after-cursor "$CURSOR" --show-cursor "${JOURNALCTL_OPTS[@]}" 2>"$ERR"); then
    echo "Warning: cursor in $STATE_FILE no longer usable (journal rotated or host rebooted); restarting from now: $(tr '\n' ' ' < "$ERR")" >&2
    rm -f "$ERR"
    cur=$(current_cursor)
    [ -n "$cur" ] && echo "$cur" > "$STATE_FILE"
    exit 0
fi
rm -f "$ERR"

NEW_CURSOR=$(printf '%s\n' "$OUTPUT" | sed -n 's/^-- cursor: //p' | tail -1)

# Drop the cursor line; print the rest as the task output
printf '%s\n' "$OUTPUT" | grep -v '^-- cursor: ' | grep -v '^-- No entries --$' | grep -v '^$' || true

[ -n "$NEW_CURSOR" ] && echo "$NEW_CURSOR" > "$STATE_FILE"
exit 0
