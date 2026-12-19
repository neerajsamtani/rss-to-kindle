#!/bin/sh
set -eu

# Some hosts, such as Railway, mount volumes owned by root and need the container started as
# root to fix that. Make the data directory writable by the app account, then rerun this script
# without privileges. Docker Compose starts the container as UID 1000, so this is skipped there.
if [ "$(id -u)" = "0" ]; then
    mkdir -p /data
    chown 1000:1000 /data
    exec setpriv --reuid=1000 --regid=1000 --clear-groups --no-new-privs -- "$0" "$@"
fi

if [ "${TAILSCALE_SERVE:-0}" = "1" ]; then
    exec tailscale-serve.sh "$@"
fi

exec "$@"
