#!/bin/bash
# Retrieve the sealed TOTP secret and initialize a USB Security dongle with it

. /etc/functions.sh
. /etc/gui_functions.sh

HOTP_SECRET="/tmp/secret/hotp.key"

mount_boot() {
	TRACE_FUNC
	# Mount local disk if it is not already mounted
	if ! grep -q /boot /proc/mounts; then
		if ! mount -o ro /boot; then
			whiptail_error --title 'ERROR' \
				--msgbox "Couldn't mount /boot.\n\nCheck the /boot device in configuration settings, or perform an OEM reset." 0 80
			return 1
		fi
	fi
}

TRACE_FUNC

if [ "$CONFIG_TPM" = "y" ]; then
	DEBUG "Sealing HOTP secret reuses TOTP sealed secret..."
	STATUS "Unsealing HOTP secret from TPM"
	tpmr.sh unseal 4d47 0,1,2,3,4,7 312 "$HOTP_SECRET" ||
		DIE "Unable to unseal HOTP secret"
	STATUS_OK "HOTP secret unsealed from TPM"
else
	# without a TPM, generate a secret based on the SHA-256 of the ROM
	STATUS "Deriving HOTP secret from ROM hash"
	secret_from_rom_hash >"$HOTP_SECRET" || DIE "Reading ROM failed"
	STATUS_OK "HOTP secret derived from ROM hash"
	mount_boot || exit 1
fi

# HOTP configuration requires USB token access.
STATUS "Preparing USB security dongle access for HOTP configuration"
enable_usb
# Detect branding from current USB state
detect_usb_security_dongle_branding
DEBUG "$DONGLE_BRAND detected via USB VID:PID"
STATUS_OK "$DONGLE_BRAND detection ready for HOTP configuration"

TRACE_FUNC

# Make sure no conflicting GPG related services are running, gpg-agent will respawn
DO_WITH_DEBUG release_scdaemon

# Query hotp_verification info and extract numeric PIN retry counter.
# Retries up to N times on communication failure.  Dies if the dongle
# is present but no numeric counter can be extracted.
query_pin_retries() {
	local var_name="$1" dongle="$2" max="${3:-3}"
	local attempt=0 info counter
	while [ $attempt -lt "$max" ]; do
		attempt=$((attempt + 1))
		info="$(hotp_verification info 2>/dev/null)" || true
		echo "$info" | grep -q "Connected device status:" || continue
		HOTP_TOKEN_INFO="$info"
		if [ "$dongle" = "Nitrokey 3" ]; then
			counter=$(echo "$info" | grep "Secrets app PIN counter:" | grep -o '[0-9][0-9]*')
		else
			counter=$(echo "$info" | grep "Card counters: Admin" | grep -o 'Admin [0-9]*' | grep -o '[0-9]*')
		fi
		if [ -n "$counter" ]; then
			eval "$var_name=\$counter"
			return 0
		fi
		# NK3 reports "PIN is not set" before first Secrets app PIN setup.
		if echo "$info" | grep -q "PIN is not set"; then
			eval "$var_name="
			return 0
		fi
		# Dongle is present but counter is missing — slot not configured.
		DIE "$DONGLE_BRAND HOTP slot is not configured"
	done
	eval "$var_name="
	return 1
}

# Initial query — if the dongle is not responding, prompt for reinsertion
# and retry once.
STATUS "Checking $DONGLE_BRAND presence for HOTP setup"
if ! query_pin_retries admin_pin_retries "$DONGLE_BRAND" 1; then
	INPUT "Insert your $DONGLE_BRAND and press Enter to configure it"
	if ! query_pin_retries admin_pin_retries "$DONGLE_BRAND" 1; then
		shred -n 10 -z -u "$HOTP_SECRET" 2>/dev/null
		DIE "Unable to communicate with $DONGLE_BRAND"
	fi
fi
STATUS_OK "$DONGLE_BRAND is present for HOTP setup"

# Re-detect branding now that the dongle is confirmed present.
detect_usb_security_dongle_branding
DEBUG "$DONGLE_BRAND detected via USB VID:PID"

# create_hotp_counter() initializes the counter to 1.
HOTP_COUNTER_SAVED=""
HOTP_COUNTER_PREV=""
HOTP_COUNTER_RESTORE_PENDING="n"
restore_saved_hotp_counter() {
	if [ "$HOTP_COUNTER_RESTORE_PENDING" = "y" ] && [ "$HOTP_COUNTER_SAVED" = "y" ]; then
		HOTP_COUNTER_RESTORE_PENDING="n"
		DEBUG "Restoring previous no-TPM HOTP counter ($HOTP_COUNTER_PREV) to /boot/kexec_hotp_counter"
		if ! mount -o remount,rw /boot 2>/dev/null; then
			WARN "Failed to remount /boot rw; cannot restore HOTP counter to $HOTP_COUNTER_PREV"
			return
		fi
		if ! printf '%s\n' "$HOTP_COUNTER_PREV" > /boot/kexec_hotp_counter 2>/dev/null; then
			WARN "Failed to write restored HOTP counter $HOTP_COUNTER_PREV to /boot/kexec_hotp_counter"
			mount -o remount,ro /boot 2>/dev/null || WARN "Failed to remount /boot ro after HOTP counter restore write failure"
			return
		fi
		if ! mount -o remount,ro /boot 2>/dev/null; then
			WARN "Failed to remount /boot ro after restoring HOTP counter to $HOTP_COUNTER_PREV"
			return
		fi
		DEBUG "Restored previous no-TPM HOTP counter to $HOTP_COUNTER_PREV"
	fi
}
trap restore_saved_hotp_counter EXIT
trap 'exit 1' INT TERM
hotp_initialize_guarded() {
	# Once hotp_initialize is attempted, a failure does not prove the dongle is
	# unchanged (set may have succeeded before check failed), so do not restore.
	HOTP_COUNTER_RESTORE_PENDING="n"
	hotp_initialize "$@"
}
if [ "$CONFIG_TPM" != "y" ] && [ -r /boot/kexec_hotp_counter ]; then
	HOTP_COUNTER_PREV="$(cat /boot/kexec_hotp_counter)"
	HOTP_COUNTER_SAVED="y"
	HOTP_COUNTER_RESTORE_PENDING="y"
	DEBUG "Saved previous no-TPM HOTP counter $HOTP_COUNTER_PREV; restore armed in case sealing fails"
fi
create_hotp_counter || DIE "Unable to create HOTP counter"
if ! hotp_counter_value="$(read_hotp_counter)"; then
	# fail_unseal was already called now we just exit
	exit 1
fi

# Truncate the secret if it is longer than the maximum HOTP secret
truncate_max_bytes 20 "$HOTP_SECRET"

TRACE_FUNC

# Check when the signing key was created to consider trying the default PIN
# (Note: we must avoid using gpg --card-status here as the Nitrokey firmware
# locks up, https://github.com/Nitrokey/nitrokey-pro-firmware/issues/54)
gpg_key_create_time="$(gpg --list-keys --with-colons 2>/dev/null | grep -m 1 '^pub:' | cut -d: -f6)"
case "$gpg_key_create_time" in
	''|*[!0-9]*) gpg_key_create_time=0 ;;
esac
if [ "$gpg_key_create_time" -gt 0 ]; then
	DEBUG "Signature key was created at $(date -d "@$gpg_key_create_time")"
else
	DEBUG "Signature key creation time unavailable"
fi
now_date="$(date '+%s')"

# Get the number of HOTP related PIN retry attempts remaining.
# NK3 uses "Secrets app PIN counter" (factory default: 8 attempts);
# all pre-NK3 devices use "Card counters: Admin" (factory default: 3 attempts).
if [ "$DONGLE_BRAND" = "Nitrokey 3" ]; then
	prompt_message="Secrets app"
else
	prompt_message="GPG Admin"
fi
DEBUG "HOTP related PIN retry counter is $admin_pin_retries"
# Show dongle firmware version with color coding so users know when to upgrade
hotpkey_fw_display "$HOTP_TOKEN_INFO" "$DONGLE_BRAND"

# Re-query and display the current PIN retry counter before each manual prompt.
# prompt_message is already set for the device type (NK3 vs older), reuse it.
show_pin_retries() {
	query_pin_retries admin_pin_retries "$DONGLE_BRAND" 3
	if [ -n "$admin_pin_retries" ]; then
		STATUS "$DONGLE_BRAND ${prompt_message} PIN retries remaining: $(pin_color "$admin_pin_retries")${admin_pin_retries}\033[0m"
	else
		STATUS "$DONGLE_BRAND ${prompt_message} PIN retries remaining: unknown"
	fi
}

# Auto-try the factory default admin PIN only for a fresh OEM Key identity
# with an untouched retry counter. The GPG UID includes the comment and email
# ("OEM Key (OEM-generated key) <oem-...>"); extract the name part before " ("
# and require an exact match so a customized identity merely containing "OEM Key"
# does not trigger default-PIN attempts. "OEM Diceware Key" does not match exactly.
admin_pin="12345678"
month_secs="$((30 * 24 * 60 * 60))"
gpg_user_name="$(gpg --list-keys --with-colons 2>/dev/null | grep -m 1 '^uid:' | cut -d: -f10)"
gpg_name_only="$(printf '%s' "$gpg_user_name" | sed 's/ (.*//')"
key_age_display="unknown"
if [ "$gpg_key_create_time" -gt 0 ]; then
	key_age_display="$(( (now_date - gpg_key_create_time) / 86400 ))d"
fi
admin_pin_status=1
if [ "$gpg_name_only" != "OEM Key" ]; then
	DEBUG "Not trying default PIN ($admin_pin): non-OEM identity '$gpg_user_name'"
elif [ "$gpg_key_create_time" -gt 0 ] && [ "$((now_date - gpg_key_create_time))" -gt "$month_secs" ]; then
	DEBUG "Not trying default PIN ($admin_pin): key_age=$key_age_display, name='$gpg_user_name'"
elif [ -z "$admin_pin_retries" ]; then
	DEBUG "Not trying default PIN ($admin_pin): PIN retry counter unavailable"
elif [ "$admin_pin_retries" -lt 3 ]; then
	DEBUG "Not trying default PIN ($admin_pin): only $admin_pin_retries attempt(s) left"
else
	STATUS "Trying ${prompt_message} PIN to seal HOTP secret on $DONGLE_BRAND (default PIN; change it after setup)"
	DEBUG "Attempting default PIN: key_age=$key_age_display, GPG name='$gpg_user_name'"
	# NK3 requires physical touch confirmation for the initialize operation
	if [ "$DONGLE_BRAND" = "Nitrokey 3" ]; then
		NOTE "Nitrokey 3 requires physical presence: touch the dongle when prompted"
	fi
	#TODO: silence the output of hotp_initialize once https://github.com/Nitrokey/nitrokey-hotp-verification/issues/41 is fixed
	STATUS "Writing HOTP secret to $DONGLE_BRAND"
	hotp_initialize_guarded "$admin_pin" $HOTP_SECRET "$hotp_counter_value" "$DONGLE_BRAND"
	admin_pin_status="$?"
	if [ "$admin_pin_status" -eq 0 ]; then
		STATUS_OK "HOTP secret written to $DONGLE_BRAND"
	fi
fi

if [ "$admin_pin_status" -ne 0 ]; then

	# If the default PIN was tried and failed, we consumed 1 attempt.
	# Re-read the counter and limit user attempts accordingly.
	# Leave at least 1 attempt unconsumed to avoid accidental lockout.
	#
	# max_attempts calculation:
	# - Read current retry counter (may be lower if default PIN consumed 1)
	# - Subtract 1 to preserve one final attempt for the user
	# - Cap at 3 to match the pre-NK3 factory default, so the user experience
	#   is consistent regardless of device.
	# - If the counter read is unreliable (0 or 1), fall back to 3 attempts
	#   so the user is never blocked from sealing.
	#
	# Example outcomes for NK3 (factory default: 8):
	#   Default PIN skipped (key >1 month old)        -> max_attempts = min(8-1, 3) = 3
	#   Default PIN tried & failed (8 -> 7 remaining) -> max_attempts = min(7-1, 3) = 3
	#   Default PIN tried & failed (4 -> 3 remaining) -> max_attempts = min(3-1, 3) = 2
	#   Default PIN tried & failed (2 -> 1 remaining) -> max_attempts = 3 (fallback, don't block)
	#   Counter read failed (0 or empty)              -> max_attempts = 3 (fallback, don't block)
	#
	# Example outcomes for pre-NK3 (factory default: 3):
	#   Default PIN skipped (key >1 month old)        -> max_attempts = min(3-1, 3) = 2
	#   Default PIN tried & failed (3 -> 2 remaining) -> max_attempts = min(2-1, 3) = 1
	#   Counter read failed (0 or empty)              -> max_attempts = 3 (fallback, don't block)
	# Re-read counter without displaying (loop will show it).
	query_pin_retries admin_pin_retries "$DONGLE_BRAND" 1
	if [ -n "$admin_pin_retries" ] && [ "$admin_pin_retries" -ge 2 ]; then
		max_attempts=$((admin_pin_retries - 1))
		[ "$max_attempts" -gt 3 ] && max_attempts=3
	else
		max_attempts=3
	fi

	# prompt user for PIN; re-query counter before each attempt so the user
	# sees the decremented count after a wrong PIN (same pattern as kexec-sign-config.sh)
	for tries in $(seq 1 $max_attempts); do
		show_pin_retries
		if [ "$tries" -eq 1 ]; then
			INPUT "Enter your $DONGLE_BRAND ${prompt_message} PIN (attempt $tries/$max_attempts):" -r -s admin_pin
		else
			INPUT "Wrong PIN - re-enter your $DONGLE_BRAND ${prompt_message} PIN (attempt $tries/$max_attempts):" -r -s admin_pin
		fi
		if hotp_initialize_guarded "$admin_pin" $HOTP_SECRET "$hotp_counter_value" "$DONGLE_BRAND"; then
			break
		fi
		if [ "$tries" -eq "$max_attempts" ]; then
			# don't leak key on failure
			shred -n 10 -z -u "$HOTP_SECRET" 2>/dev/null
			case "$DONGLE_BRAND" in
			"Nitrokey 3")
				DIE "Setting HOTP secret on $DONGLE_BRAND failed after $max_attempts attempts. To reset ${prompt_message} PIN: redo Re-Ownership, or use Nitrokey App 2, or contact Nitrokey support."
				;;
			"Nitrokey Pro" | "Nitrokey Storage")
				DIE "Setting HOTP secret on $DONGLE_BRAND failed after $max_attempts attempts. To reset GPG Admin PIN: redo Re-Ownership, or use Nitrokey App 2, or contact Nitrokey support."
				;;
			"Librem Key")
				DIE "Setting HOTP secret on $DONGLE_BRAND failed after $max_attempts attempts. To reset GPG Admin PIN: redo Re-Ownership or contact Purism support."
				;;
			*)
				DIE "Setting HOTP secret failed after $max_attempts attempts"
				;;
			esac
		fi
	done
else
	# Default PIN was accepted — security reminder, not a fatal error.
	# NOTE prints blank lines before/after and is always visible; no INPUT needed.
	NOTE "Default ${prompt_message} PIN detected.  Change it via Options --> OEM Factory Reset / Re-Ownership."
fi

# HOTP key no longer needed
shred -n 10 -z -u "$HOTP_SECRET" 2>/dev/null

# hotp_initialize sets the dongle counter and verifies once; a
# successful check advances the dongle to C+1. Keep stored counter in
# sync so the next unseal-hotp check uses the same value.
increment_hotp_counter "$hotp_counter_value" >/dev/null || \
	DIE "Unable to increment hotp counter"

STATUS_OK "$DONGLE_BRAND initialized successfully"

exit 0
