#!/bin/bash
# Boot a USB installation

. /etc/functions.sh
. /tmp/config

TRACE_FUNC

if [ "$CONFIG_TPM" = "y" ]; then
	# Extend PCR4 before touching any USB content so sealed secrets cannot be
	# unsealed by code executing from parsed media.
	# User explicitly requested USB boot, so a failed extend is reported but does
	# not block the requested boot path.
	INFO "TPM: Extending PCR[4] with content of string 'usb' for USB boot"
	tpmr.sh extend -ix 4 -ic usb || WARN "Failed to extend TPM PCR[4]"
fi

STATUS "Scanning USB for boot media"
DO_WITH_DEBUG media-scan.sh usb || recovery "Something failed during USB boot"
