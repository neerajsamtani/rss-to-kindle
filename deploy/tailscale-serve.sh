#!/bin/bash
# Run the web app behind Tailscale Serve inside one container, for hosts without a trusted
# private proxy of their own. Gunicorn binds to loopback so only Serve, which sets the
# Tailscale-User-Login header, can reach it.
set -euo pipefail

if ! command -v tailscaled >/dev/null; then
    echo "TAILSCALE_SERVE=1 needs an image built with WITH_TAILSCALE=1." >&2
    exit 1
fi

socket=/tmp/tailscaled.sock
state_dir=/data/tailscale
tailscaled_pid=""
up_pid=""
web_pid=""

shutdown() {
    # Let Gunicorn drain the active job before taking the node off the tailnet.
    if [ -n "$web_pid" ]; then
        kill -TERM "$web_pid" 2>/dev/null || true
        wait "$web_pid" || true
    fi
    if [ -n "$up_pid" ]; then
        kill -TERM "$up_pid" 2>/dev/null || true
    fi
    if [ -n "$tailscaled_pid" ]; then
        kill -TERM "$tailscaled_pid" 2>/dev/null || true
        wait "$tailscaled_pid" || true
    fi
    exit 0
}
trap shutdown TERM INT

ts() {
    tailscale --socket="$socket" "$@"
}

mkdir -p "$state_dir"
# Containers on hosts like Railway have no TUN device, so use userspace networking.
tailscaled --tun=userspace-networking --statedir="$state_dir" --socket="$socket" &
tailscaled_pid=$!

for _ in $(seq 50); do
    [ -S "$socket" ] && break
    sleep 0.2
done

up_args=(--reset --hostname="${TS_HOSTNAME:-rss-to-kindle}")
if [ -n "${TS_AUTHKEY:-}" ]; then
    up_args+=(--auth-key="$TS_AUTHKEY")
fi
# On first start without an auth key, this prints a login URL to the logs and waits. Bash
# defers traps until a foreground command ends, so wait on it in the background instead.
ts up "${up_args[@]}" &
up_pid=$!
wait "$up_pid"
up_pid=""
ts serve reset
ts serve --bg http://127.0.0.1:8000

WEB_BIND=127.0.0.1:8000 "$@" &
web_pid=$!

# If either process exits, stop the other and exit so the platform restarts the container.
set +e
wait -n "$web_pid" "$tailscaled_pid"
status=$?
echo "A service process exited with status $status; stopping the container." >&2
kill -TERM "$web_pid" "$tailscaled_pid" 2>/dev/null
wait
exit 1
