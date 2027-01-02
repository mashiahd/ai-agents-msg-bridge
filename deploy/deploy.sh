#!/usr/bin/env bash
# Move this instance to a tagged version. Run as root.
#   deploy.sh                       the latest version, such as v1.2.3. Nothing to do when it is already here
#   deploy.sh <tag>                 backup, check out, install, migrate, restart, health check
#   deploy.sh <tag> --rollback      the same without migrations, to go back to an older version
#   --no-backup                     go on even if the backup fails
set -euo pipefail
umask 022  # the service user must be able to read the new files

HEALTH_SECONDS=${HEALTH_SECONDS:-60}
APP_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
source "$APP_DIR/deploy/instance.sh"  # SERVICE and SERVICE_USER, from the folder name
source "$APP_DIR/deploy/ui.sh"
ROLLBACK_HINT=""
UNFINISHED="$APP_DIR/.git/deploy-unfinished"  # holds the last version that worked, while an update is not done

trap 'clean_up_ui $?' EXIT

die() {
    printf '\n  %s✗ %s%s\n\n' "$RED" "$*" "$OFF" >&2
    exit 1
}

usage() {
    die "usage: deploy.sh [<tag>] [--no-backup]   or: deploy.sh <tag> --rollback"
}

failed() {
    clean_up_ui 1
    {
        printf '\n  %sThe update did not finish.%s Your messages and settings are safe.\n\n' "$BOLD" "$OFF"
        printf '  Try again:             sudo %s/deploy/deploy.sh\n' "$APP_DIR"
        printf '  Or go back:            sudo %s\n' "$ROLLBACK_HINT"
        printf '  What the app says:     sudo journalctl -u %s -n 100\n\n' "$SERVICE"
    } >&2
}

switch_version() {
    git checkout --quiet --detach "$1"
}

restart_app() {
    systemctl restart "$SERVICE"
}

main() {
    local tag="" rollback=0 no_backup=0 argument
    for argument in "$@"; do
        case "$argument" in
            --rollback) rollback=1 ;;
            --no-backup) no_backup=1 ;;
            -*) usage ;;
            *)
                [ -z "$tag" ] || usage
                tag="$argument"
                ;;
        esac
    done
    [ -n "$tag" ] || [ "$rollback" -eq 0 ] || usage  # going back needs a version
    [ -z "$tag" ] || [[ "$tag" =~ ^[A-Za-z0-9][A-Za-z0-9._/+-]*$ ]] || die "not a valid tag name: $tag"
    [ "$(id -u)" -eq 0 ] || die "Please run this as root: sudo $APP_DIR/deploy/deploy.sh"

    title "ai-agents-msg-bridge" "Updating ${APP_DIR##*/}"
    cd "$APP_DIR"
    [ -f .env ] || die "no .env here: run deploy/install.sh first"
    local changes
    changes="$(git status --porcelain)"
    [ -z "$changes" ] || die "the folder has local changes, nothing was touched (see: git status)"

    git fetch --tags --quiet || die "git fetch failed, nothing was touched"
    if [ -z "$tag" ]; then
        local versions
        versions="$(git tag --list --sort=-version:refname | grep -E '^v[0-9]+\.[0-9]+\.[0-9]+$' || true)"
        tag="${versions%%$'\n'*}"
        [ -n "$tag" ] || die "no version like v1.2.3 found, nothing was touched"
        if [ ! -f "$UNFINISHED" ] && git merge-base --is-ancestor "refs/tags/$tag^{commit}" HEAD; then
            good "You already have the latest version, $tag, or newer. Nothing to do."
            note "To install it again: sudo $APP_DIR/deploy/deploy.sh $tag"
            echo
            return
        fi
    fi
    local target
    if ! target="$(git rev-parse -q --verify "refs/tags/$tag^{commit}")"; then
        # a rollback may also name the exact commit this script printed earlier
        if [ "$rollback" -eq 1 ] && [[ "$tag" =~ ^[0-9a-f]{40}$ ]]; then
            target="$(git rev-parse -q --verify "$tag^{commit}")" || die "unknown commit: $tag"
        else
            die "unknown tag: $tag"
        fi
    fi

    local host port
    host="$(env_value HOST)"
    port="$(env_value PORT)"
    [[ "$host" =~ ^[0-9A-Fa-f:.]+$ ]] || die "HOST in .env is not an IP address"
    [[ "$port" =~ ^[0-9]{1,5}$ ]] || die "PORT in .env is not a number"

    local previous
    previous="$(git describe --tags --exact-match HEAD 2>/dev/null || git rev-parse HEAD)"
    if [ -f "$UNFINISHED" ]; then
        previous="$(cat "$UNFINISHED")"
        warn "The last update did not finish, so everything is done again. The version before it: $previous"
    fi
    say "From $(git describe --tags --exact-match HEAD 2>/dev/null || git rev-parse HEAD) to ${BOLD}$tag${OFF}"
    echo

    STEPS=6
    run_step "Making a backup" "An encrypted backup was made" \
        as_service_user "$APP_DIR/.venv/bin/python" -m functions.funcs_backup
    if [ "$STATUS" -ne 0 ]; then
        [ "$no_backup" -eq 1 ] || [ -f "$UNFINISHED" ] ||
            die "The backup failed, so nothing was touched. Why: $LOG  To go on without one: --no-backup"
        warn "Going on without a new backup"
    fi

    ROLLBACK_HINT="$APP_DIR/deploy/deploy.sh $previous --rollback"
    trap failed EXIT
    echo "$previous" >"$UNFINISHED"
    step "Getting the files of $tag" "The files of $tag are in place" switch_version "$target"
    step "Installing the libraries" "All libraries are installed and verified" \
        .venv/bin/pip install --require-hashes -r requirements.txt
    if [ "$rollback" -eq 0 ]; then
        step "Updating the database" "The database is up to date" \
            as_service_user "$APP_DIR/.venv/bin/alembic" upgrade head
    else
        step "Leaving the database as it is" "The database was left as it is" true
    fi
    step "Restarting the app" "The app was restarted" restart_app
    step "Checking that the app answers" "The app is running and healthy" wait_until_healthy "$HEALTH_SECONDS"
    rm -f -- "$UNFINISHED"
    trap - EXIT
    clean_up_ui 0
    heading "${GREEN}Done: you are on $tag${OFF}"
    if ! as_service_user "$APP_DIR/.venv/bin/python" -m functions.funcs_account_cli exists 2>/dev/null; then
        warn "There is no login for the admin pages yet. Make one: sudo $APP_DIR/deploy/password.sh"
    fi
    note "To go back: sudo $ROLLBACK_HINT"
    echo
}

# one line, so bash has read everything before the checkout replaces this file
main "$@"; exit
