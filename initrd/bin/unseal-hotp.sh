#!/bin/bash
# Retrieve the sealed HOTP secret from the TPM NVRAM and read the counter from
# /boot, unseal the secret and compute the hotp

. /etc/functions.sh

HOTP_SECRET="/tmp/secret/hotp.key"

mount_boot_or_die() {
	TRACE_FUNC
	# Mount local disk if it is not already mounted
	if ! grep -q /boot /proc/mounts; then
		mount -o ro /boot ||
			fail_unseal "Unable to mount /boot" || exit 1
	fi
}

TRACE_FUNC

# Read the HOTP counter from the /boot file instead of the TPM, separate from
# the Heads rollback counter, to avoid sharing one counter.
# get the current value of the HOTP counter from the file
if [ "$CONFIG_TPM" != "y" ]; then
	mount_boot_or_die
fi

if ! hotp_counter_value="$(read_hotp_counter)"; then
	# fail_unseal was already called now we just exit
	exit 1
fi

if [ "$CONFIG_TPM" = "y" ]; then
	if [ "$CONFIG_TPM2_TOOLS" = "y" ]; then
		# ensure primary handle exists before any TPM2 operation, to keep
		# messaging consistent with unseal-totp.sh
		if [ ! -f "/tmp/secret/primary.handle" ]; then
			fail_unseal "Unable to unseal HOTP secret from TPM; no TPM primary handle. Reset the TPM (Options -> TPM/TOTP/HOTP Options -> Reset the TPM in the GUI)." || exit 1
		fi
	fi
	DEBUG "Unsealing HOTP secret reuses TOTP sealed secret..."
	# debug unseal too; no password argument
	STATUS "Unsealing HOTP secret from TPM"
	if ! DO_WITH_DEBUG tpmr.sh unseal 4d47 0,1,2,3,4,7 312 "$HOTP_SECRET"; then
		if counter_readable; then
			fail_unseal "Unable to unseal HOTP secret from TPM; TPM rollback counter intact. Use the GUI menu (Options -> TPM/TOTP/HOTP Options -> Generate new TOTP/HOTP secret) to reseal." || exit 1
		else
			fail_unseal "Unable to unseal HOTP secret from TPM; TPM rollback counter broken or missing, reset TPM (see Options -> TPM/TOTP/HOTP Options -> Reset the TPM) and then generate a new secret." || exit 1
		fi
	fi
	STATUS_OK "HOTP secret unsealed from TPM"
else
	# without a TPM, generate a secret based on the SHA-256 of the ROM
	secret_from_rom_hash >"$HOTP_SECRET" || fail_unseal "Reading ROM failed" || exit 1
fi

# Truncate the secret if it is longer than the maximum HOTP secret
truncate_max_bytes 20 "$HOTP_SECRET"

if ! hotp_code=$(hotp "$hotp_counter_value" <"$HOTP_SECRET"); then
	shred -n 10 -z -u "$HOTP_SECRET" 2>/dev/null
	fail_unseal 'Unable to compute HOTP hash?' || exit 1
fi

shred -n 10 -z -u "$HOTP_SECRET" 2>/dev/null

increment_hotp_counter "$hotp_counter_value" > /dev/null || DIE "Unable to increment hotp counter"

# we do not always check the rc. so we we only write the code to stdout after everything succeeded.
echo -n "$hotp_code"

exit 0
