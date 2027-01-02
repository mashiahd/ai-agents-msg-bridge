#!/usr/bin/env bash
# The login of this instance: the only way to change its password. Run as root.
#   password.sh                      a new password. Everybody is logged out
#   password.sh --username <name>    also change the username
#   password.sh --otp-off            turn the second step off, when the phone is lost
set -euo pipefail

APP_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
source "$APP_DIR/deploy/instance.sh"  # SERVICE and SERVICE_USER, from the folder name
source "$APP_DIR/deploy/ui.sh"
trap 'clean_up_ui $?' EXIT

die() {
    printf '\n  %s✗ %s%s\n\n' "$RED" "$*" "$OFF" >&2
    exit 1
}

[ "$(id -u)" -eq 0 ] || die "Please run this as root: sudo $APP_DIR/deploy/password.sh"
cd "$APP_DIR"
[ -f .env ] || die "This instance is not installed yet. Run deploy/install.sh first"

case "${1:-}" in
    "") title "ai-agents-msg-bridge" "A new password for ${APP_DIR##*/}"; run=(password) ;;
    --username)
        [ $# -eq 2 ] || die "usage: password.sh --username <name>"
        title "ai-agents-msg-bridge" "A new username and password for ${APP_DIR##*/}"
        run=(password --username "$2")
        ;;
    --otp-off)
        [ $# -eq 1 ] || die "usage: password.sh --otp-off"
        title "ai-agents-msg-bridge" "Turning the second step off for ${APP_DIR##*/}"
        run=(otp-off)
        ;;
    *) die "usage: password.sh [--username <name>] or password.sh --otp-off" ;;
esac
as_service_user "$APP_DIR/.venv/bin/python" -m functions.funcs_account_cli "${run[@]}"
echo
