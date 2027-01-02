#!/usr/bin/env bash
# First installation on the app server. Run as root from a clone in /opt/ai-agents-msg-bridge,
# or in /opt/ai-agents-msg-bridge-<name> for each further instance on the same server.
# Safe to run again: an existing .env or config.toml keeps its content.
set -euo pipefail
umask 022  # the service user must be able to read the code

BASE_DIR="${BASE_DIR:-/opt}"
UNIT_DIR="${UNIT_DIR:-/etc/systemd/system}"
APP_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
source "$APP_DIR/deploy/instance.sh"  # SERVICE and SERVICE_USER, from the folder name
source "$APP_DIR/deploy/ui.sh"
trap 'clean_up_ui $?' EXIT

die() {
    printf '\n  %s✗ %s%s\n\n' "$RED" "$*" "$OFF" >&2
    exit 1
}

# Print the folder of every other instance here that already has this value in its .env.
others_with() {
    local file value
    for file in "$BASE_DIR"/ai-agents-msg-bridge/.env "$BASE_DIR"/ai-agents-msg-bridge-*/.env; do
        [ -f "$file" ] && [ "$file" != "$APP_DIR/.env" ] || continue
        value="$(env_value "$1" "$file")"
        [ "$value" != "$2" ] || echo "${file%/.env}"
    done
}

ask_host() {
    local addresses=() answer number
    read -r -a addresses <<<"$(hostname -I 2>/dev/null || true) 127.0.0.1"
    say "${BOLD}Which address should the app open on?${OFF}"
    note "You open the admin pages there in your browser. Not a domain name."
    for number in "${!addresses[@]}"; do
        printf '      %s%s%s  %s' "$CYAN" "$((number + 1))" "$OFF" "${addresses[$number]}"
        [ "${addresses[$number]}" != 127.0.0.1 ] || printf '  %s(only from this server itself, for an Nginx on it)%s' "$DIM" "$OFF"
        printf '\n'
    done
    while true; do
        read -r -p "  Number or address [1]: " answer || die "no address given"
        answer="${answer:-1}"
        if [[ "$answer" =~ ^[1-9][0-9]?$ ]] && [ "$answer" -le "${#addresses[@]}" ]; then
            answer="${addresses[$((answer - 1))]}"
        fi
        if host="$(python3.14 -I -c '
import ipaddress, sys
text = sys.argv[1].strip()
address = ipaddress.ip_address(text)
if "%" in text or address.is_unspecified or address.is_multicast:
    sys.exit(1)
print(address)
' "$answer" 2>/dev/null)"; then
            return
        fi
        warn "That is not an address I can use. It looks like 192.168.1.20"
    done
}

ask_port() {
    local suggested=8000 taken
    while [ -n "$(others_with PORT "$suggested")" ]; do
        suggested=$((suggested + 1))
    done
    echo
    say "${BOLD}Which port?${OFF}"
    note "Every instance on this server needs its own. If you do not care, press Enter."
    while true; do
        read -r -p "  Port [$suggested]: " port || die "no port given"
        port="${port:-$suggested}"
        if ! [[ "$port" =~ ^[1-9][0-9]{3,4}$ ]] || [ "$port" -lt 1024 ] || [ "$port" -gt 65535 ]; then
            warn "A port is a number from 1024 to 65535."
            continue
        fi
        taken="$(others_with PORT "$port")"
        [ -n "$taken" ] || return 0
        warn "Port $port is already used by $taken."
    done
}

ask_username() {
    echo
    say "${BOLD}Which username do you want for the admin pages?${OFF}"
    note "I make a strong password for it and show it at the end."
    while true; do
        read -r -p "  Username [admin]: " username || die "no username given"
        username="${username:-admin}"
        username="${username,,}"
        [[ ! "$username" =~ ^[a-z0-9][a-z0-9._-]{1,31}$ ]] || return 0
        warn "Use 2 to 32 characters: a-z, 0-9, dot, _ or -"
    done
}

create_user() {
    if ! getent group "$SERVICE_USER" >/dev/null; then
        groupadd --system "$SERVICE_USER"
    fi
    if ! id -u "$SERVICE_USER" >/dev/null 2>&1; then
        useradd --system --gid "$SERVICE_USER" --no-create-home --home-dir /nonexistent \
            --shell /usr/sbin/nologin "$SERVICE_USER"
    fi
}

# Code belongs to root and only root may change it. data/, logs/ and .env are handled in write_settings.
protect_code() {
    find "$APP_DIR" \( -path "$APP_DIR/data" -o -path "$APP_DIR/logs" -o -path "$APP_DIR/.env" \) -prune \
        -o -exec chown -h root:root {} +
    find "$APP_DIR" \( -path "$APP_DIR/data" -o -path "$APP_DIR/logs" -o -path "$APP_DIR/.env" \) -prune \
        -o ! -type l -exec chmod go-w,a+rX {} +
}

install_libraries() {
    if [ ! -x .venv/bin/pip ] && ! python3.14 -m venv .venv; then
        echo "could not create .venv. Install the venv module of Python 3.14"
        return 1
    fi
    .venv/bin/pip install --require-hashes -r requirements.txt
}

write_settings() {
    if [ ! -f .env ]; then
        # Python writes the file itself, so the key is never on a command line or on screen.
        .venv/bin/python -I -c '
import os
import sys

from cryptography.fernet import Fernet

path, host, port = sys.argv[1:]
with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="ascii") as file:
    file.write(f"HOST={host}\nPORT={port}\nFERNET_KEY={Fernet.generate_key().decode()}\n")
' "$APP_DIR/.env" "$host" "$port"
    fi
    chown -h "$SERVICE_USER:$SERVICE_USER" .env
    chmod 600 .env
    if [ ! -f config.toml ]; then
        sed 's/^secure = false/secure = true/' config.toml.example >config.toml.new
        mv config.toml.new config.toml
    fi
    if ! grep -q '^secure = true' config.toml; then
        echo "set secure = true under [cookie] in config.toml, then run this again"
        return 1
    fi
    chmod 644 config.toml
    for folder in data logs; do
        if [ -L "$folder" ]; then
            echo "$folder is a link. It must be a real folder"
            return 1
        fi
        mkdir -p "$folder"
        chown -R -h "$SERVICE_USER:$SERVICE_USER" "$folder"
        chmod -R u+rwX,go-rwx "$folder"
    done
}

prepare_database() {
    as_service_user "$APP_DIR/.venv/bin/alembic" upgrade head
}

# The unit in the repository is the one of the first instance: fill in this one.
register_service() {
    sed -e "s|/opt/ai-agents-msg-bridge|$APP_DIR|g" -e "s|=msgbridge\$|=$SERVICE_USER|" \
        -e "s|^Description=.*|Description=$SERVICE|" deploy/ai-agents-msg-bridge.service >"$UNIT_DIR/$SERVICE.service.new"
    chmod 644 "$UNIT_DIR/$SERVICE.service.new"
    mv -f "$UNIT_DIR/$SERVICE.service.new" "$UNIT_DIR/$SERVICE.service"
    systemctl daemon-reload
    systemctl enable "$SERVICE"
}

certificate_fingerprint() {
    as_service_user "$APP_DIR/.venv/bin/python" -c '
import sys
from pathlib import Path
from functions.funcs_tls import read_fingerprint
print(read_fingerprint(Path(sys.argv[1])))
' "$APP_DIR/data/tls/app.crt"
}

start_app() {
    systemctl restart "$SERVICE"
    wait_until_healthy 60
}

title "ai-agents-msg-bridge" "Installing ${APP_DIR##*/}. This takes about two minutes."

[ "$(id -u)" -eq 0 ] || die "Please run this as root: sudo deploy/install.sh"
[ "${APP_DIR%/*}" = "$BASE_DIR" ] || die "The folder must be $BASE_DIR/$SERVICE. This copy is in $APP_DIR"
command -v python3.14 >/dev/null || die "Python 3.14 is missing. Install it with its venv module, then run this again"
for tool in git curl systemctl; do
    command -v "$tool" >/dev/null || die "$tool is missing. Install it, then run this again"
done
good "This server has everything it needs"
cd "$APP_DIR"
username="admin"

if [ -f .env ]; then
    host="$(env_value HOST)"
    port="$(env_value PORT)"
    taken="$(others_with PORT "$port")"
    [ -z "$taken" ] || die "The port $port in .env is already used by $taken"
    taken="$(others_with FERNET_KEY "$(env_value FERNET_KEY)")"
    [ -z "$taken" ] || die "The encryption key in .env is the one of $taken. Every instance needs its own"
    good "Found your settings and kept them: $host, port $port"
else
    heading "Three questions"
    ask_host
    ask_port
    ask_username
fi

heading "Installing"
STEPS=7
step "Creating a user and group for the app" "The app has its own user and group, ${BOLD}$SERVICE_USER${OFF}. Nobody can log in with it" create_user
step "Protecting the code" "The code is protected: the app cannot change itself" protect_code
step "Installing the libraries (the longest step)" "All libraries are installed and verified" install_libraries
step "Creating the encryption key and settings" "Your encryption key and settings are ready" write_settings
step "Preparing the database" "The database is ready" prepare_database
step "Registering the service" "The app will start by itself with the server" register_service
step "Starting the app" "The app is running and healthy" start_app

url_host="$host"
[[ "$url_host" != *:* ]] || url_host="[$url_host]"
heading "${GREEN}Installed${OFF}"
say "Folder    $APP_DIR"
say "Service   $SERVICE"
say "User      $SERVICE_USER (group: the same name)"
say "Address   $url_host, port $port"

heading "Your login"
# it writes to the terminal itself, so the password does not get into a file when this output does
if ! as_service_user "$APP_DIR/.venv/bin/python" -m functions.funcs_account_cli create --username "$username"; then
    warn "The login was not made yet. Do it in an SSH window: sudo $APP_DIR/deploy/install.sh"
fi

heading "What now"
if [ "$host" = 127.0.0.1 ]; then
    say "1. Only this server itself can open the app. For the first visit, run this on your own computer:"
    command_line "ssh -L $port:127.0.0.1:$port ${SUDO_USER:-<user>}@<this server>"
    say "   and open there:"
else
    say "1. Open this in your browser and log in:"
fi
command_line "https://$url_host:$port"
note "The browser warns, because the app made its certificate itself. Compare its SHA-256 fingerprint:"
note "$(certificate_fingerprint)"
say "2. Turn on the second step with your phone: page Login & security."
say "3. Save a copy of this file away from this server. Without it, the stored keys can never be opened:"
command_line "$APP_DIR/.env"
say "4. Do you have a domain name and an Nginx? The Address page has the configuration for it."
echo
