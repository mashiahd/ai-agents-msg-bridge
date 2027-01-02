#!/usr/bin/env bash
# Sourced by install.sh and deploy.sh, not run: how they talk to the admin. Colours only on a real terminal.
# What the commands print goes to $LOG, which is shown only when something fails.
set -euo pipefail

if [ -t 1 ] && [ -z "${NO_COLOR:-}" ] && [ "${TERM:-dumb}" != dumb ]; then
    BOLD=$'\e[1m' DIM=$'\e[2m' RED=$'\e[31m' GREEN=$'\e[32m' YELLOW=$'\e[33m' CYAN=$'\e[36m' OFF=$'\e[0m'
    LIVE=1
else
    BOLD="" DIM="" RED="" GREEN="" YELLOW="" CYAN="" OFF=""
    LIVE=0
fi
LOG="$(mktemp "${TMPDIR:-/tmp}/ai-agents-msg-bridge.XXXXXX.log")"
SPINNER=""
STEP=0
STEPS=0
STATUS=0
STEP_STARTS=1  # where the output of the latest step begins in $LOG

stop_spinner() {
    [ -n "$SPINNER" ] || return 0
    kill "$SPINNER" 2>/dev/null || true
    wait "$SPINNER" 2>/dev/null || true
    SPINNER=""
    printf '\r\e[K\e[?25h'
}

title() {
    printf '\n  %s%s%s\n' "$BOLD$CYAN" "$1" "$OFF"
    [ -z "${2:-}" ] || printf '  %s%s%s\n' "$DIM" "$2" "$OFF"
    echo
}

heading() { printf '\n  %s%s%s\n\n' "$BOLD" "$1" "$OFF"; }
say() { printf '  %s\n' "$1"; }
note() { printf '      %s%s%s\n' "$DIM" "$1" "$OFF"; }
good() { printf '  %s✓%s %s\n' "$GREEN" "$OFF" "$1"; }
warn() { printf '  %s!%s %s\n' "$YELLOW" "$OFF" "$1" >&2; }
command_line() { printf '      %s%s%s\n' "$CYAN" "$1" "$OFF"; }

# run_step "Doing it" "It is done" command...   Sets STATUS, never stops the script.
run_step() {
    local doing="$1" done="$2" place=""
    shift 2
    STEP=$((STEP + 1))
    [ "$STEPS" -eq 0 ] || place="${DIM}[$STEP/$STEPS]$OFF "
    printf '\n--- %s\n' "$doing" >>"$LOG"
    STEP_STARTS=$(($(wc -c <"$LOG") + 1))
    if [ "$LIVE" -eq 1 ]; then
        (
            trap 'exit 0' TERM
            while true; do
                for frame in ⠋ ⠙ ⠹ ⠸ ⠼ ⠴ ⠦ ⠧ ⠇ ⠏; do
                    printf '\r\e[?25l  %s%s%s %s%s...' "$CYAN" "$frame" "$OFF" "$place" "$doing"
                    sleep 0.1
                done
            done
        ) &
        SPINNER=$!
    fi
    # a subshell of its own, so that the first command that fails ends the step
    set +e
    (
        set -e
        "$@"
    ) >>"$LOG" 2>&1 </dev/null
    STATUS=$?
    set -e
    stop_spinner
    if [ "$STATUS" -eq 0 ]; then
        printf '  %s✓%s %s%s\n' "$GREEN" "$OFF" "$place" "$done"
    else
        printf '  %s✗%s %s%s\n' "$RED" "$OFF" "$place" "$doing did not work" >&2
    fi
}

# The same, but a failure ends the script and shows why.
step() {
    run_step "$@"
    [ "$STATUS" -eq 0 ] || give_up
}

give_up() {
    {
        printf '\n  %sWhat went wrong%s\n\n' "$BOLD" "$OFF"
        tail -c "+$STEP_STARTS" "$LOG" | tail -n 12 | sed "s/^/      $RED/; s/\$/$OFF/"
        printf '\n  Fix this and run the same command again. That is safe, and it keeps what is already done.\n'
        printf '  %sAll the details: %s%s\n\n' "$DIM" "$LOG" "$OFF"
    } >&2
    exit 1
}

# Call at the end of the script's own EXIT trap.
clean_up_ui() {
    stop_spinner
    [ "${1:-1}" -ne 0 ] || rm -f -- "$LOG"
}
