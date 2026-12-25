#!/bin/sh
# Sync when Wi-Fi connects, and every half hour while the Kindle is awake. A sleeping Kindle
# suspends this script with everything else, so it never wakes the device or its radio.

while :; do
	state=$(lipc-get-prop com.lab126.wifid cmState 2>/dev/null)
	if [ -z "$state" ] || [ "$state" = CONNECTED ]; then
		sh /mnt/us/extensions/character-guides/sync.sh >/dev/null 2>&1
	fi
	if command -v lipc-wait-event >/dev/null 2>&1; then
		lipc-wait-event -s 1800 com.lab126.wifid cmConnected >/dev/null 2>&1
		# Give DNS a moment, and never spin if the event tool itself fails.
		sleep 10
	else
		sleep 1800
	fi
done
