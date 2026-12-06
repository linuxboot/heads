#!/bin/bash
# Retrieve the sealed HOTP secret from the TPM NVRAM and read the counter from
# /boot, unseal the secret and compute the hotp

. /etc/functions.sh

HOTP_SECRET="/tmp/secret/hotp.key"
HOTP_COUNTER_BOOT="/boot/kexec_hotp_counter"
TPM_SIZE=312
TPM1_NVRAM_SPACE=505a
TPM2_HOTP_COUNTER_ID=11fe23d

mount_boot_or_die() {
	TRACE_FUNC
	# Mount local disk if it is not already mounted
	if ! grep -q /boot /proc/mounts; then
		mount -o ro /boot ||
			DIE "Unable to mount /boot"
	fi
}

read_hotp_counter() {
  TRACE_FUNC
  local hotp_counter_value HOTP_COUNTER_FILE
  HOTP_COUNTER_FILE="/tmp/hotp_counter_value"
  if [ "$CONFIG_TPM" != "y" ]; then
    mount -o remount,rw /boot
    if [ -s "$HOTP_COUNTER_BOOT" ]; then
      IFS= read -r hotp_counter_value < "$HOTP_COUNTER_BOOT"
    else
      DEBUG "Counter read failed from $HOTP_COUNTER_BOOT"
	    fail_unseal "HOTP counter file not found. If you just reinstalled an OS, you need to reseal the HOTP secret" || return 1
    fi
    mount -o remount,ro /boot
  elif [ "$CONFIG_TPM2_TOOLS" = "y" ]; then
    tpmr.sh counter_read -ix "$TPM2_HOTP_COUNTER_ID" >"$HOTP_COUNTER_FILE" ||
      DEBUG "Counter read failed for index $TPM2_HOTP_COUNTER_ID"
    hotp_counter_value="$(cut -d ':' -f2 < "$HOTP_COUNTER_FILE" | tr -d ' \n')"
    if [[ "$hotp_counter_value" =~ ^[0-9a-fA-F]+$ ]]; then
      # else we will fail below, when checking for decimal value
      hotp_counter_value="$((16#$hotp_counter_value))"
    fi
    rm -f "$HOTP_COUNTER_FILE" 2>/dev/null
  else
    # TPM1.2
    tpmr.sh unseal "$TPM1_NVRAM_SPACE" 0,1,2,3,4,7 "$TPM_SIZE" "$HOTP_COUNTER_FILE" ||
    		DEBUG "Unable to unseal HOTP counter"
    IFS= read -r hotp_counter_value < "$HOTP_COUNTER_FILE"
    rm -f "$HOTP_COUNTER_FILE" 2>/dev/null
  fi
  if ! [[ "$hotp_counter_value" =~ ^[0-9]+$ ]]; then
    DEBUG "Read invalid HOTP counter data"
	  fail_unseal "Unable to read HOTP counter" || return 1
  fi
  echo -n "$hotp_counter_value"
  return 0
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

if ! hotp "$hotp_counter_value" <"$HOTP_SECRET"; then
	shred -n 10 -z -u "$HOTP_SECRET" 2>/dev/null
	fail_unseal 'Unable to compute HOTP hash?' || exit 1
fi

shred -n 10 -z -u "$HOTP_SECRET" 2>/dev/null

increment_hotp_counter "$hotp_counter_value" > /dev/null || DIE "Unable to increment hotp counter"

exit 0
