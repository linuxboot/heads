#!/bin/bash
set -o pipefail

. /etc/functions.sh
. /etc/gui_functions.sh

# Automatically boot to a bootable USB medium if present.  This is for
# unattended boot; there is no UI.
# There are three possible results:
# * Automatic boot occurs - script does not return (kexec happens)
# * User interrupted automatic boot - script returns 0.  Skip normal boot and go
#   to the boot menu (don't prompt for two automatic boots).
# * No automatic boot was attempted - script returns nonzero.  Continue with
#   normal automatic boot.

# These may DIE for failure, nonzero exit is correct (USB boot wasn't possible)
enable_usb

# Extend PCR4 before touching any USB content so sealed secrets cannot be
# unsealed by code executing from parsed media (mirrors usb-init.sh).
# Autoboot is unattended and has a safe fallback (return nonzero so normal boot
# continues), so a failed extend aborts USB autoboot instead of continuing.
if [ "$CONFIG_TPM" = "y" ]; then
	INFO "TPM: Extending PCR[4] with content of string 'usb' for USB boot"
	tpmr.sh extend -ix 4 -ic usb || { WARN "Failed to extend TPM PCR[4]"; exit 1; }
fi

enable_usb_storage

mkdir -p /media

parse_boot_options()
{
	BOOTDIR="$1"
	for i in $(find "$BOOTDIR" -name '*.cfg'); do
		kexec-parse-boot.sh "$BOOTDIR" "$i"
	done
}

# Look for any bootable USB medium.
# Try whole disks first (a dd-written hybrid ISO like Kicksecure is an
# iso9660 filesystem on the whole device, hidden behind its partition
# table), then partitions. The mount below skips any device that is not a
# mountable filesystem. Fixes linuxboot/heads#2008.
list_usb_storage disks > /tmp/usb-autoboot-usb-storage
list_usb_storage >> /tmp/usb-autoboot-usb-storage
# The two listings can overlap (whole disk sdX vs its partition sdX1),
# so dedupe preserving first-seen order before probing.
awk '!seen[$0]++' /tmp/usb-autoboot-usb-storage > /tmp/usb-autoboot-usb-storage.dedup
mv /tmp/usb-autoboot-usb-storage.dedup /tmp/usb-autoboot-usb-storage
while read -u 4 -r USB_BLOCK_DEVICE; do
	mount "$USB_BLOCK_DEVICE" /media 2>/dev/null || continue
	USB_DEFAULT_BOOT="$(parse_boot_options /media | head -1)"
	if [ -n "$USB_DEFAULT_BOOT" ]; then
		# Boot automatically, unless the user interrupts.
		STATUS "Found bootable USB: $(echo "$USB_DEFAULT_BOOT" | cut -d '|' -f 1)"
		if ! pause_automatic_boot; then
			# User interrupted, go to boot menu
			umount /media
			exit 0
		fi
		STATUS "Booting from USB"
		kexec-boot.sh -b /media -e "$USB_DEFAULT_BOOT"
		# If kexec-boot.sh returned, the boot obviously did not occur,
		# return nonzero below so the normal OS boot will continue.
	fi
	umount /media
done 4</tmp/usb-autoboot-usb-storage

# No bootable USB medium found
exit 1
