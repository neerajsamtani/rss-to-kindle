
# The server puts API and TOKEN above this file and the client's files below it. The whole
# script is piped into a root shell on the Kindle, so nothing is started until finish() at the
# end. If the connection drops halfway, run it again.
DIR=/mnt/us/extensions/character-guides

restore_root() {
	/usr/sbin/mntroot ro 2>/dev/null
	if awk '$2 == "/" { o = $4 } END { exit (o !~ /^rw(,|$)/) }' /proc/mounts; then
		echo "WARNING: the system partition is still writable. Restart the Kindle now."
	fi
}

start_with_kindle() {
	[ -d /etc/upstart ] || return 1
	trap restore_root EXIT
	# Without this, a dropped connection would end the script before it restores anything.
	trap 'exit 1' HUP INT TERM PIPE
	/usr/sbin/mntroot rw || return 1
	cat >/etc/upstart/character-guides.conf <<'END_OF_JOB' || return 1
start on framework_ready
stop on stopping filesystems
respawn
respawn limit 3 60
console none
exec /bin/sh /mnt/us/extensions/character-guides/watch.sh
END_OF_JOB
	restore_root
	trap - EXIT
	/sbin/stop character-guides >/dev/null 2>&1
	/sbin/start character-guides >/dev/null
}

finish() {
	printf "API='%s'\nTOKEN='%s'\n" "$API" "$TOKEN" >"$DIR/config"
	echo "Checking for guides..."
	sh "$DIR/sync.sh"
	if start_with_kindle; then
		echo "Done. New guides will arrive on their own whenever this Kindle is on Wi-Fi."
	else
		echo "Automatic sync could not be set up. Use Sync Dictionaries in KUAL instead."
	fi
}

for tool in curl sha256sum cmp; do
	if ! command -v "$tool" >/dev/null 2>&1; then
		echo "This Kindle has no $tool, so the client can't run."
		exit 1
	fi
done
# An earlier install may be running the files about to be replaced.
/sbin/stop character-guides >/dev/null 2>&1
mkdir -p "$DIR" || exit 1
