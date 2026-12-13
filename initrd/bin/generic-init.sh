#!/bin/bash
# Boot from a local disk installation

. /etc/functions.sh
. /tmp/config

mount_boot()
{
	TRACE_FUNC
	# Mount local disk if it is not already mounted
	if ! grep -q /boot /proc/mounts ; then
		enable_boot_usb_storage "${CONFIG_BOOT_DEV:-}" ||
			WARN "Unable to enable USB storage. Trying the configured /boot mount."
		mount -o ro /boot \
			|| recovery "Unable to mount /boot"
	fi
}


# Confirm we have a good TOTP unseal and ask the user for next choice
while true; do
	echo "y) Default boot"
	echo "n) TOTP does not match"
	echo "r) Recovery boot"
	echo "u) USB boot"
	echo "m) Boot menu"

	if ! confirm_totp "Boot mode"; then
		recovery 'Failed to unseal TOTP'
	fi

	if [ "$totp_confirm" = "r" ]; then
		recovery "User requested recovery shell"
	fi

	if [ "$totp_confirm" = "n" ]; then
		INFO "To correct clock drift: date -s HH:MM:SS"
		INFO "and save it to the RTC: hwclock -w"
		INFO "then reboot and try again"
		recovery "TOTP mismatch"
	fi

	if [ "$totp_confirm" = "u" ]; then
		exec /bin/usb-init.sh
		continue
	fi

	if [ "$totp_confirm" = "m" ]; then
		# Try to select a kernel from the menu
		mount_boot
		DO_WITH_DEBUG kexec-select-boot.sh -m -b /boot -c "grub.cfg"
		continue
	fi

	if [ "$totp_confirm" = "y" -o -n "$totp_confirm" ]; then
		# Try to boot the default
		mount_boot
		# A cancel (exit 3) returns to the prompt below instead of reaching
		# recovery; a genuine failure (1) and the different-ISO status (2,
		# unreachable here without -a) still reach recovery.
		DO_WITH_DEBUG kexec-select-boot.sh -b /boot -c "grub.cfg"
		status=$?
		if [ "$status" -ne 0 ] && [ "$status" -ne 3 ]; then
			recovery "Failed default boot"
		fi
	fi

done

recovery "Something failed during boot"
