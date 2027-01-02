#!/usr/bin/env bash
# Remove this instance from the server for good: service, data, backups, code, user and group. Run as root.
# Nothing is touched until the word "remove" is typed. Safe to run again when it stopped halfway.
set -euo pipefail

BASE_DIR="${BASE_DIR:-/opt}"
UNIT_DIR="${UNIT_DIR:-/etc/systemd/system}"
APP_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
source "$APP_DIR/deploy/instance.sh"  # SERVICE and SERVICE_USER, from the folder name
source "$APP_DIR/deploy/ui.sh"
trap 'clean_up_ui $?' EXIT
UNIT="$UNIT_DIR/$SERVICE.service"

die() {
    printf '\n  %s✗ %s%s\n\n' "$RED" "$*" "$OFF" >&2
    exit 1
}

stop_service() {
    if [ -e "$UNIT" ]; then
        systemctl disable --now "$SERVICE"
    fi
    # the setup, or anything else that still runs as this user
    if id -u "$SERVICE_USER" >/dev/null 2>&1 && pgrep -u "$SERVICE_USER" >/dev/null; then
        pkill -u "$SERVICE_USER" || true
        sleep 2
        pkill -KILL -u "$SERVICE_USER" || true
    fi
}

delete_service() {
    rm -f -- "$UNIT"
    systemctl daemon-reload
    systemctl reset-failed "$SERVICE" 2>/dev/null || true
}

delete_user() {
    if id -u "$SERVICE_USER" >/dev/null 2>&1; then
        userdel "$SERVICE_USER"
    fi
    # userdel usually takes the group along, but that depends on the server's settings
    if getent group "$SERVICE_USER" >/dev/null; then
        groupdel "$SERVICE_USER"
    fi
}

delete_folder() {
    rm -rf --one-file-system -- "$APP_DIR"
}

check_all_gone() {
    local left=0
    if [ -e "$APP_DIR" ]; then echo "still here: $APP_DIR"; left=1; fi
    if [ -e "$UNIT" ]; then echo "still here: $UNIT"; left=1; fi
    if id -u "$SERVICE_USER" >/dev/null 2>&1; then echo "still here: user $SERVICE_USER"; left=1; fi
    if getent group "$SERVICE_USER" >/dev/null; then echo "still here: group $SERVICE_USER"; left=1; fi
    return "$left"
}

main() {
    title "ai-agents-msg-bridge" "Removing ${APP_DIR##*/}"
    [ $# -eq 0 ] || die "This needs no options: sudo $APP_DIR/deploy/remove.sh"
    [ "$(id -u)" -eq 0 ] || die "Please run this as root: sudo $APP_DIR/deploy/remove.sh"
    [ "${APP_DIR%/*}" = "$BASE_DIR" ] || die "This copy is not an installed instance, it is in $APP_DIR"

    say "${BOLD}${RED}This deletes for good, and nobody can bring it back:${OFF}"
    echo
    say "• all messages, agents, keys and settings of this instance"
    say "• all its backups on this server"
    say "• the folder    $APP_DIR"
    say "• the service   $SERVICE"
    say "• the user and group   $SERVICE_USER"
    echo
    say "Other instances on this server are not touched."
    note "Want to keep something? Stop here, and download a backup from the Backups page. To open it"
    note "one day you also need the backup passphrase and a copy of $APP_DIR/.env"
    echo
    local answer
    read -r -p "  To go on, type ${BOLD}remove${OFF}: " answer || answer=""
    if [ "$answer" != remove ]; then
        echo
        good "Nothing was removed"
        echo
        return
    fi

    cd /
    heading "Removing"
    STEPS=5
    step "Stopping the app" "The app is stopped" stop_service
    step "Deleting the service" "The service is gone" delete_service
    step "Deleting the user and group $SERVICE_USER" "The user and group $SERVICE_USER are gone" delete_user
    step "Deleting the folder" "The folder is gone, with the messages, keys and backups in it" delete_folder
    step "Checking that nothing is left" "Nothing of it is left on this server" check_all_gone

    heading "${GREEN}Removed${OFF}"
    say "What is left is outside this server, only you can remove it:"
    echo
    say "• Nginx, if you use it: its site file and certificate"
    say "• Firewall: the rule for its port"
    say "• Cloudflare, if you use it: its host name and rules"
    say "• WasenderAPI: its webhook"
    say "• Telegram, if you used it: Settings > Devices, end its session"
    echo
    note "Your terminal may still be in the deleted folder. To leave it: cd ~"
    echo
}

# one line, so bash has read everything before this file deletes itself
main "$@"; exit
