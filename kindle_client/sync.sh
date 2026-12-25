#!/bin/sh
# Download new character guides and remove ones deleted in the web app.
# Runs as root under the Kindle's BusyBox shell: stick to POSIX, and delete only fixed paths,
# so that an empty variable can never turn into a wider removal.

DIR=/mnt/us/extensions/character-guides
TARGET=/mnt/us/documents/dictionaries
LOCK=/tmp/character-guides.lock
INSTALLED="$DIR/installed"
TAB=$(printf '\t')
. "$DIR/config"

say() {
	echo "$*"
	echo "$(date '+%Y-%m-%d %H:%M:%S') $*" >>"$DIR/sync.log"
}

# The token goes in through stdin so it never shows up in the process list.
api() {
	printf 'header = "Authorization: Bearer %s"\n' "$TOKEN" |
		curl -fsS -K - --connect-timeout 15 --max-time 60 "$@"
}

is_guide() {
	case "$1" in
	character-guide-*.mobi) ;;
	*) return 1 ;;
	esac
	case "$1" in
	*[!a-z0-9.-]*) return 1 ;;
	esac
}

if ! mkdir "$LOCK" 2>/dev/null; then
	pid=$(cat "$LOCK/pid" 2>/dev/null)
	if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
		echo "Another sync is running."
		exit 0
	fi
	# Left over from a sync that was killed. Its files are simply overwritten.
fi
echo $$ >"$LOCK/pid"
trap 'rm -rf /tmp/character-guides.lock' EXIT
trap 'exit 1' INT TERM HUP

if [ -f "$DIR/sync.log" ]; then
	tail -n 100 "$DIR/sync.log" >"$LOCK/log" && cat "$LOCK/log" >"$DIR/sync.log"
fi
touch "$INSTALLED"
mkdir -p "$TARGET"

if ! api "$API/device/manifest" >"$LOCK/manifest" 2>"$LOCK/error"; then
	say "Could not reach the library: $(head -n 1 "$LOCK/error")"
	exit 1
fi
# Anything else, such as a Wi-Fi login page, must not look like an empty library.
if [ "$(head -n 1 "$LOCK/manifest")" != "guides 1" ]; then
	say "The library sent an unexpected answer."
	exit 1
fi

failed=0
changed=0

forget() {
	grep -v "^$1 " "$INSTALLED" >"$LOCK/installed"
	cat "$LOCK/installed" >"$INSTALLED"
}

tail -n +2 "$LOCK/manifest" >"$LOCK/guides"
while IFS="$TAB" read -r id sum name url; do
	case "$url" in
	https://* | http://127.0.0.1:*) ;;
	*) url= ;;
	esac
	if [ -z "$url" ] || ! is_guide "$name"; then
		say "Skipped an entry this client does not understand."
		failed=1
		continue
	fi
	if grep -qx "$id $name" "$INSTALLED" && [ -f "$TARGET/$name" ]; then
		continue
	fi
	if ! curl -fsS --connect-timeout 15 --max-time 300 -o "$LOCK/guide" "$url" 2>"$LOCK/error"; then
		say "Could not download $name: $(head -n 1 "$LOCK/error" | cut -c 1-120)"
		failed=1
		continue
	fi
	if [ "$(sha256sum "$LOCK/guide" | cut -d ' ' -f 1)" != "$sum" ]; then
		say "$name arrived damaged. It will be tried again."
		failed=1
		continue
	fi
	# Listed only once it is complete, so an interrupted copy is repeated.
	forget "$id"
	if ! cat "$LOCK/guide" >"$TARGET/$name" || ! cmp -s "$LOCK/guide" "$TARGET/$name"; then
		say "Could not save $name. Is the Kindle full?"
		failed=1
		continue
	fi
	echo "$id $name" >>"$INSTALLED"
	changed=$((changed + 1))
	say "Installed $name"
done <"$LOCK/guides"

cat "$INSTALLED" >"$LOCK/before"
while read -r id name; do
	if ! grep -q "^$id$TAB" "$LOCK/guides" && is_guide "$name"; then
		rm -f "/mnt/us/documents/dictionaries/$name"
		forget "$id"
		changed=$((changed + 1))
		say "Removed $name"
	fi
done <"$LOCK/before"

cut -d ' ' -f 1 "$INSTALLED" >"$LOCK/ack"
api --data-binary "@$LOCK/ack" "$API/device/ack" >/dev/null 2>&1

sync
[ "$changed" -gt 0 ] || [ "$failed" -gt 0 ] || echo "Character guides are up to date."
exit "$failed"
