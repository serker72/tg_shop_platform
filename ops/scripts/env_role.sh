#!/bin/sh
# Clears the secrets of the other host in a shared env file (two-host deploy, see README.md).
# Usage: ops/scripts/env_role.sh app|obs [env file]   (make env-role ROLE=app|obs [ENV_FILE=.env])
#        ops/scripts/env_role.sh --list app|obs       (prints the secret keys of a role)
#
# One .env is created on VPS 2 (make env), filled for both hosts, completed by make obs-up
# (SENTRY_DSN, URGENTRY_BOOTSTRAP_*) and copied to VPS 1. Then:
#   ROLE=app (VPS 1, application): clears the observability secrets (OBS_SECRETS);
#   ROLE=obs (VPS 2, monitoring):  clears the application secrets (APP_SECRETS).
# SENTRY_DSN and non-secret values are kept on both hosts. BOT_WORKER_MAX_BOTS,
# BOT_LEASE_TTL_SECONDS and BOT_RECONCILE_INTERVAL_SECONDS are non-secret app settings,
# not part of APP_SECRETS (same as DEFAULT_TIMEZONE).
# Secret values are cleared, keys stay (`KEY=`), so
# env_check.sh finds every key of .env.example; comments, order and other lines are unchanged.
# Every `[export ]KEY=...` line of a listed key is cleared (duplicates, quoted values, `KEY= value`);
# such a line is written as `[export ]KEY=` without a trailing CR (other CRLF lines stay as is).
# The file is replaced atomically (temp file in the same dir + mv, mode 600).
# Symlinked env files are refused (mv would replace the link).
# Idempotent: nothing to clear -> file untouched. Secret values are never printed.
set -eu

APP_SECRETS="POSTGRES_PASSWORD POSTGRES_MONITORING_PASSWORD REDIS_PASSWORD RABBITMQ_PASSWORD
MINIO_SECRET_KEY STORAGE_ACCESS_KEY STORAGE_SECRET_KEY ENCRYPTION_KEY ENCRYPTION_KEYS_OLD
MASTER_BOT_TOKEN LOG_BOT_TOKEN MASTER_BOT_PROXY_URL"
OBS_SECRETS="GRAFANA_ADMIN_PASSWORD CROWDSEC_BOUNCER_KEY OBS_AUTH_HASH URGENTRY_BOOTSTRAP_PASSWORD
URGENTRY_BOOTSTRAP_PAT ALERT_TELEGRAM_BOT_TOKEN ALERT_TELEGRAM_BOT_PROXY_URL"

usage() {
    echo "usage: make env-role ROLE=app|obs [ENV_FILE=.env]" >&2
    echo "  ROLE=app — VPS 1 (application): clears observability secrets" >&2
    echo "  ROLE=obs — VPS 2 (monitoring): clears application secrets" >&2
    exit 2
}

if [ "${1:-}" = --list ]; then
    case ${2:-} in
        app) printf '%s\n' "$APP_SECRETS" | tr ' ' '\n' ;;  # one key per line
        obs) printf '%s\n' "$OBS_SECRETS" | tr ' ' '\n' ;;
        *) usage ;;
    esac
    exit 0
fi

role=${1:-}
file=${2:-.env}
case $role in
    app) clear=$OBS_SECRETS; other=obs ;;
    obs) clear=$APP_SECRETS; other=app ;;
    *) usage ;;
esac
if [ -L "$file" ]; then
    echo "ERROR: $file is a symlink; run env-role on the real file (ENV_FILE=<target>)" >&2
    exit 1
fi
[ -f "$file" ] || { echo "ERROR: $file not found" >&2; exit 1; }

tmp=""
cleanup() { [ -z "$tmp" ] || rm -f -- "$tmp"; }
trap cleanup EXIT

# clean_to SRC: writes SRC with the values of $clear removed into a new temp file $tmp.
clean_to() {
    tmp=$(mktemp "$(dirname -- "$1")/.$(basename -- "$1").role.XXXXXX")
    chmod 600 "$tmp"
    awk -v keys="$clear" '
    BEGIN { n = split(keys, a, /[[:space:]]+/); for (i = 1; i <= n; i++) if (a[i] != "") k[a[i]] = 1 }
    {
        if (match($0, /^[ \t]*(export[ \t]+)?[A-Za-z_][A-Za-z0-9_]*=/)) {
            head = substr($0, 1, RLENGTH)
            key = head
            sub(/=$/, "", key)
            sub(/^[ \t]*(export[ \t]+)?/, "", key)
            if (key in k) { print head; next }
        }
        print
    }' "$1" >"$tmp"
}

# replace SRC: atomically moves $tmp over SRC (mode 600).
replace() {
    mv -f -- "$tmp" "$1"
    tmp=""
    chmod 600 "$1"
}

clean_to "$file"
if cmp -s "$file" "$tmp"; then
    rm -f -- "$tmp"; tmp=""
    echo "OK: $file has no $other secrets (ROLE=$role), unchanged"
else
    replace "$file"
    echo "Cleared $other secrets in $file (ROLE=$role)"
fi
