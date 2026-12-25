#!/bin/sh
# Remove the client. Guides already on the Kindle stay; delete them like any other book.

/sbin/stop character-guides 2>/dev/null
restore_root() {
	/usr/sbin/mntroot ro
	if awk '$2 == "/" { o = $4 } END { exit (o !~ /^rw(,|$)/) }' /proc/mounts; then
		echo "WARNING: the system partition is still writable. Restart the Kindle now."
	fi
}

if [ -f /etc/upstart/character-guides.conf ]; then
	trap restore_root EXIT
	trap 'exit 1' HUP INT TERM PIPE
	/usr/sbin/mntroot rw && rm -f /etc/upstart/character-guides.conf
fi
rm -rf /mnt/us/extensions/character-guides
echo "Character guide sync was removed."
