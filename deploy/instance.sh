#!/usr/bin/env bash
# Sourced by install.sh and deploy.sh, not run. The folder name says which instance this is:
#   /opt/ai-agents-msg-bridge          service ai-agents-msg-bridge          user msgbridge
#   /opt/ai-agents-msg-bridge-<name>   service ai-agents-msg-bridge-<name>   user msgbridge-<name>
# Expects APP_DIR. Sets SERVICE and SERVICE_USER, or fails when the folder names no instance.
set -euo pipefail

if ! [[ "${APP_DIR##*/}" =~ ^ai-agents-msg-bridge(-[a-z]([a-z0-9-]{0,18}[a-z0-9])?)?$ ]]; then
    echo "the folder must be called ai-agents-msg-bridge or ai-agents-msg-bridge-<name>." >&2
    echo "<name>: up to 20 of a-z, 0-9 and -, starting with a letter, not ending with -" >&2
    exit 1
fi
SERVICE="${APP_DIR##*/}"
# shellcheck disable=SC2034  # used by the scripts that source this file
SERVICE_USER="msgbridge${SERVICE#ai-agents-msg-bridge}"

# Read one value from an .env. The file is never run as a script: the service user can write it.
env_value() {
    sed -n "s/^$1=//p" "${2:-$APP_DIR/.env}" | tail -n 1 | tr -d "\"'\r "
}

as_service_user() {
    runuser -u "$SERVICE_USER" -- "$@"
}

# Wait until the app answers its health check, on its own address and with its own certificate.
wait_until_healthy() {
    local seconds="$1" tls_name=ai-agents-msg-bridge.internal host port deadline
    host="$(env_value HOST)"
    port="$(env_value PORT)"
    [[ "$host" != *:* ]] || host="[$host]"
    deadline=$((SECONDS + seconds))
    until curl --fail --silent --noproxy '*' --max-time 5 --cacert "$APP_DIR/data/tls/app.crt" \
        --resolve "$tls_name:$port:$host" "https://$tls_name:$port/health" >/dev/null; do
        if [ "$SECONDS" -ge "$deadline" ]; then
            echo "the app did not answer /health within ${seconds}s"
            return 1
        fi
        sleep 2
    done
}
