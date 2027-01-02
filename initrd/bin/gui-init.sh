#!/bin/bash
# Boot from a local disk installation

BOARD_NAME=${CONFIG_BOARD_NAME:-${CONFIG_BOARD}}
MAIN_MENU_TITLE="${BOARD_NAME} | $CONFIG_BRAND_NAME Boot Menu"
export BG_COLOR_MAIN_MENU="normal"

. /etc/functions.sh
. /etc/gui_functions.sh
. /etc/gpg_functions.sh
. /etc/luks-functions.sh
. /tmp/config
RESEAL_SIGNATURE_REFUSED="n"

# Detect the terminal this gui-init session is running on.  The user
# interacting with gui-init (via whiptail) is the source of truth for the
# "active" terminal — prompts, GPG/pinentry, and input all go to/from there.
# $(tty) works here because cttyhack (exec'd by /init) has already replaced
# fd0/1/2 with the correct console device before launching this script.
# Fall back to /sys/class/tty/console/active (last entry = preferred console,
# same source used by systemd and busybox cttyhack) when tty is unavailable.
detect_heads_tty

# skip_to_menu is set if the user selects "continue to the main menu" from any
# error, so we will indeed go to the main menu even if other errors occur.  It's
# reset when we reach the main menu so the user can retry from the main menu and
# # see errors again.
skip_to_menu="false"
INTEGRITY_GATE_REQUIRED="n"

mount_boot() {
	TRACE_FUNC
	# Mount local disk if it is not already mounted
	while ! grep -q /boot /proc/mounts; do
		# try to mount if CONFIG_BOOT_DEV exists
		if [ -e "$CONFIG_BOOT_DEV" ]; then
			if mount -o ro "$CONFIG_BOOT_DEV" /boot; then
				continue
			fi
		fi
		if [ "$CONFIG_IGNORE_MISSING_BOOT_DEV" = "y" ]; then
			# users can explicitly set this to boot smoothly from USB with firmware verification.
			# we return 1 to signal that the boot device was not mounted but expected.
			# the caller is responsible for handling this case appropriately
			DEBUG "Ignoring missing boot device mode is enabled. CONFIG_BOOT_DEV=$CONFIG_BOOT_DEV"
			return 1
		fi

		# CONFIG_BOOT_DEV doesn't exist or couldn't be mounted, so give user options.
		# LUKS_PARTITION_DETECTED is set by detect_boot_device (via mount_possible_boot_device)
		# when it skips a LUKS partition -- reuse that result to distinguish
		# "OS installed without separate /boot" from "no OS found at all".
		BG_COLOR_MAIN_MENU="error"
		local boot_msg
		if [ "${LUKS_PARTITION_DETECTED:-n}" = "y" ]; then
			boot_msg="An encrypted OS was detected but no separate /boot partition was found.\n\n$CONFIG_BRAND_NAME requires a separate, unencrypted /boot partition.\n\nMost OS installers do not create this layout by default. Only DVD/live\nISOs that detect legacy boot (BIOS/CSM mode) will offer the correct\npartition scheme. Use 'Boot from USB' to boot a live ISO and reinstall\nyour OS with a separate /boot partition.\n\nHow would you like to proceed?"
		else
			boot_msg="No bootable OS was found on any disk.\n\n$CONFIG_BRAND_NAME requires a separate, unencrypted /boot partition\ncontaining grub configuration files.\n\nIf you are installing an OS for the first time, use 'Boot from USB' to\nboot a live ISO. Only DVD/live ISOs that detect legacy boot (BIOS/CSM)\nwill offer the correct partition scheme with a separate /boot.\n\nHow would you like to proceed?"
		fi
		whiptail_error --title "ERROR: No /boot Partition Found" \
			--menu "$boot_msg" 0 80 4 \
			'u' ' Boot from USB' \
			'b' ' Select a new boot device' \
			'i' ' Set ignore missing boot device mode' \
			'm' ' Continue to the main menu' \
			'x' ' Exit to recovery shell' \
			2>/tmp/whiptail || recovery "GUI menu failed"

		option=$(cat /tmp/whiptail)
		case "$option" in
		u)
			BG_COLOR_MAIN_MENU="normal"
			exec /bin/usb-init.sh
			;;
		b)
			if config-gui.sh boot_device_select; then
				# update CONFIG_BOOT_DEV
				# shellcheck source=/dev/null
				. /tmp/config
				BG_COLOR_MAIN_MENU="normal"
			fi
			;;
		i)
			if config-gui.sh ignore_missing_boot_dev; then
				# set CONFIG_IGNORE_MISSING_BOOT_DEV
				# shellcheck source=/dev/null
				. /tmp/config
				BG_COLOR_MAIN_MENU="normal"
			fi
			;;
		m)
			skip_to_menu="true"
			break
			;;
		*)
			recovery "User requested recovery shell"
			;;
		esac
	done
}

# verify_global_hashes() is defined in /etc/gui_functions.sh

prompt_update_checksums() {
	TRACE_FUNC
	# Signing /boot with -r increments the TPM rollback counter.  If the counter
	# is broken or absent (tpm_reset_required), the increment will fail and DIE.
	# The user must reset the TPM first; that flow re-creates the counter.
	if [ "$CONFIG_TPM" = "y" ] && tpm_reset_required; then
		whiptail_error --title 'TPM Reset Required' \
			--msgbox "Cannot sign /boot: TPM state is inconsistent.\n\nReset the TPM first (Options -> TPM/TOTP/HOTP Options -> Reset the TPM), then update checksums." 0 80
		return 1
	fi
	if (whiptail_warning --title 'Update Checksums and sign all files in /boot' \
		--yesno "You have chosen to update the checksums and sign all of the files in /boot.\n\nThis means that you trust that these files have not been tampered with.\n\nYou will need your GPG key available, and this change will modify your disk.\n\nDo you want to continue?" 0 80); then
		if update_checksums; then
			return 0
		fi
		# update_checksums may have set the TPM-reset-required marker
		# during its execution (e.g. check_tpm_counter hit "out of
		# resources").  Show the targeted TPM message instead of the
		# generic failure so the user knows exactly what to do.
		if tpm_reset_required; then
			whiptail_error --title 'TPM Reset Required' \
				--msgbox "Cannot sign /boot: TPM state is inconsistent.\n\nReset the TPM first (Options -> TPM/TOTP/HOTP Options -> Reset the TPM), then update checksums." 0 80
		else
			whiptail_error --title 'ERROR' \
				--msgbox "Failed to update checksums / sign default config" 0 80
		fi
		return 1
	fi
	return 1
}

gate_reseal_with_integrity_report() {
	TRACE_FUNC
	local token_ok="y"
	if tpm_reset_required; then
		debug_tpm_reset_required_state
		whiptail_error --title 'ERROR: TPM Reset Required' \
			--msgbox "TPM state is inconsistent for sealing/unsealing operations.\n\nReset the TPM first (Options -> TPM/TOTP/HOTP Options -> Reset the TPM)." 0 80
		return 1
	fi

	if [ "$INTEGRITY_GATE_REQUIRED" != "y" ]; then
		DEBUG "Skipping integrity gate: no TOTP/HOTP failure context"
		return 0
	fi

	INTEGRITY_REPORT_HASH_STATE="UNKNOWN"
	STATUS "Running integrity report before resealing secrets"
	report_integrity_measurements
	local report_rc=$?
	DEBUG "gate_reseal_with_integrity_report: report_integrity_measurements rc=$report_rc"
	DEBUG "gate_reseal_with_integrity_report: INTEGRITY_REPORT_HASH_STATE=$INTEGRITY_REPORT_HASH_STATE"
	if [ "$INTEGRITY_REPORT_HASH_STATE" = "OK" ]; then
		DEBUG "gate_reseal_with_integrity_report: integrity is OK, skipping investigation and detached signature verification"
		STATUS_OK "Integrity checks passed for reseal prerequisites"
	elif [ "$INTEGRITY_REPORT_HASH_STATE" = "UNTRUSTED (DETACHED SIGNATURE MISSING)" ] \
		&& [ "$CONFIG_IGNORE_MISSING_BOOT_DEV" = "y" ] \
		&& ! mount_boot; then
		DEBUG "gate_reseal_with_integrity_report: boot device is missing. ignored per enabled CONFIG_IGNORE_MISSING_BOOT_DEV"
		# No signature validation runs on this path; update_totp's
		# mounted-branch reseal guard re-checks /boot when it sees this.
		GATE_SKIPPED_SIGNATURE_VALIDATION="y"
		STATUS "Integrity checks passed for reseal prerequisites. Boot device is missing."
	else
		DEBUG "returned from integrity report, now running investigation"
		STATUS "Investigating integrity discrepancies before resealing"
		if ! investigate_integrity_discrepancies; then
			DEBUG "investigation indicated problem, aborting gate"
			WARN "Integrity investigation did not clear discrepancies; reseal action aborted"
			return 1
		fi

		DEBUG "gate_reseal_with_integrity_report: about to verify detached signature"
		STATUS "Verifying /boot detached signature before resealing"
		DEBUG "ls -l /boot/kexec.sig: $(ls -l /boot/kexec.sig 2>/dev/null || echo missing)"
		if ! detached_kexec_signature_valid /boot; then
			DEBUG "detached_kexec_signature_valid failed"
			WARN "Detached signature verification failed; refusing reseal action"
			local sig_fail_msg
			sig_fail_msg="Cannot proceed with sealing new secrets because /boot/kexec.sig could not be verified with your current keyring.\n\nTreat /boot as untrusted and recover ownership first."
			whiptail_error --title 'ERROR: Signature Verification Failed' \
				--msgbox "$sig_fail_msg" 0 80
			return 1
		fi
		# Clear skip marker only after a real signature validation succeeded.
		GATE_SKIPPED_SIGNATURE_VALIDATION=""
		STATUS_OK "Integrity checks passed for reseal prerequisites"
	fi

	if [ -x /bin/hotp_verification ]; then
		token_ok="n"
		while [ "$token_ok" != "y" ]; do
			enable_usb
			# wait_for_gpg_card already called release_scdaemon on success,
			# starting the NK3 CCID teardown.  This safety call covers the
			# case where scdaemon was restarted between then and now.
			release_scdaemon
			DEBUG "gate_reseal_with_integrity_report: checking HOTP token presence"
			STATUS "Checking $DONGLE_BRAND presence before sealing"
			if hotp_verification info >/dev/null 2>&1; then
				STATUS_OK "$DONGLE_BRAND present and accessible"
				token_ok="y"
				break
			fi
			DEBUG "gate_reseal_with_integrity_report: HOTP token not accessible"
			if ! whiptail_warning --title "$DONGLE_BRAND Required" \
				--yes-button "Retry" --no-button "Abort" \
				--yesno "Your $DONGLE_BRAND must be present before sealing new secrets.\n\nInsert the dongle and choose Retry, or Abort." 0 80; then
				return 1
			fi
		done
	fi

	if ! whiptail_warning --title 'Integrity Gate Passed' \
		--yesno "Integrity checks completed.\n\nProceed with TOTP/HOTP reseal action?" 0 80; then
		return 1
	fi
	INTEGRITY_GATE_REQUIRED="n"
	return 0
}

verify_boot_signature_for_reseal() {
	TRACE_FUNC
	if detached_kexec_signature_valid /boot; then
		RESEAL_SIGNATURE_REFUSED="n"
		return 0
	fi
	WARN "Detached signature verification failed; refusing reseal action"
	RESEAL_SIGNATURE_REFUSED="y"
	whiptail_error --title 'ERROR: Signature Verification Failed' \
		--msgbox "Cannot proceed with sealing new secrets because /boot/kexec.sig could not be verified with your current keyring.\n\nTreat /boot as untrusted and recover ownership first." 0 80
	return 1
}

generate_totp_hotp() {
	TRACE_FUNC
	tpm_owner_passphrase="$1" # May be empty, will prompt if needed and empty
	if [ "$CONFIG_TPM" = "y" ] && tpm_reset_required; then
		debug_tpm_reset_required_state
		whiptail_error --title 'ERROR: TPM Reset Required' \
			--msgbox "Cannot generate a new TPM-backed TOTP/HOTP secret while TPM state is inconsistent.\n\nReset the TPM first (Options -> TPM/TOTP/HOTP Options -> Reset the TPM)." 0 80
		return 1
	fi
	if [ "$CONFIG_TPM" != "y" ] && [ -x /bin/hotp_verification ]; then
		# If we don't have a TPM, but we have a HOTP USB Security dongle
		TRACE_FUNC
		/bin/seal-hotpkey.sh ||
			DIE "Failed to generate HOTP secret"
	else
		# Refuse before seal-totp.sh replaces the TOTP secret when a TPM2
		# HOTP counter index belongs to rollback protection (or cannot be
		# inspected), so TOTP and HOTP cannot diverge. create_hotp_counter()
		# keeps this check as defense in depth.
		if [ "$CONFIG_TPM" = "y" ] && [ -x /bin/hotp_verification ]; then
			check_hotp_counter_index_safe_for_reseal
		fi
		if /bin/seal-totp.sh "$BOARD_NAME" "$tpm_owner_passphrase"; then
			if [ -x /bin/hotp_verification ]; then
				# If we have a TPM and a HOTP USB Security dongle
				if [ "$CONFIG_TOTP_SKIP_QRCODE" != y ]; then
					INPUT "Once you have scanned the QR code, press Enter to configure your $DONGLE_BRAND"
				fi
				TRACE_FUNC
				/bin/seal-hotpkey.sh || DIE "Failed to generate HOTP secret"
			else
				if [ "$CONFIG_TOTP_SKIP_QRCODE" != y ]; then
					INPUT "Once you have scanned the QR code, press Enter to continue"
				fi
			fi
			clear
		else
			# seal-totp.sh already printed an explanatory error (e.g. missing
			# primary handle) and guided the user to reset the TPM.  Don't add
			# confusing generic warnings here, just propagate failure.
			return 1
		fi
	fi
}

prompt_missing_gpg_key_action() {
	TRACE_FUNC
	local retry_label retry_msg
	# Signature refusal is not a missing signing key: the signature error was
	# already reported by verify_boot_signature_for_reseal. Do not prompt.
	if [ "${RESEAL_SIGNATURE_REFUSED:-n}" = "y" ]; then
		return 1
	fi
	# we don't want to prompt the user for a missing gpg key if there is no /boot device
	# and the config tells us to ignore these errors.
	if [ "$CONFIG_IGNORE_MISSING_BOOT_DEV" = "y" ] && ! mount_boot; then
		return 1
	fi
	if [ "$CONFIG_HAVE_GPG_KEY_BACKUP" = "y" ]; then
		retry_label=" Retry (insert $DONGLE_BRAND or backup USB drive)"
		retry_msg="Cannot sign /boot because no private GPG signing key is available ($DONGLE_BRAND not inserted, wiped, or key not set up).\n\nInsert your $DONGLE_BRAND or backup USB drive and retry.\n\nHow would you like to proceed?"
	else
		retry_label=" Retry (after connecting $DONGLE_BRAND)"
		retry_msg="Cannot sign /boot because no private GPG signing key is available ($DONGLE_BRAND not inserted, wiped, or key not set up).\n\nInsert your $DONGLE_BRAND and retry.\n\nHow would you like to proceed?"
	fi
	whiptail_error --title "ERROR: GPG signing key unavailable" \
		--menu "$retry_msg" 0 80 5 \
		'r' "$retry_label" \
		'F' ' OEM Factory Reset / Re-Ownership' \
		'K' ' Reprovision USB Security dongle from GPG key backup' \
		'm' ' Return to main menu' \
		'x' ' Exit to recovery shell' \
		2>/tmp/whiptail || recovery "GUI menu failed"

	option=$(cat /tmp/whiptail)
	case "$option" in
	r)
		return 0
		;;
	F)
		oem-factory-reset.sh
		;;
	K)
		reprovision_smartcard_from_backup
		;;
	x)
		recovery "User requested recovery shell"
		;;
	m | *)
		return 1
		;;
	esac
}

update_totp() {
	TRACE_FUNC
	# update the TOTP code
	date=$(date "+%Y-%m-%d %H:%M:%S %Z")
	tries=0
	if [ "$CONFIG_TPM" != "y" ]; then
		TOTP="NO TPM"
	else
		TOTP=$(HEADS_NONFATAL_UNSEAL=y unseal-totp.sh)
		if [ $? -ne 0 ]; then
			local totp_menu_text
			INTEGRITY_GATE_REQUIRED="y"
			BG_COLOR_MAIN_MENU="error"
			if [ "$skip_to_menu" = "true" ]; then
				return 1 # Already asked to skip to menu from a prior error
			fi

			DEBUG "TPM state at TOTP failure:"
			DEBUG "$(pcrs)"

			totp_menu_text=$(
				cat <<EOF
ERROR: $CONFIG_BRAND_NAME couldn't generate the TOTP code.

After OEM Factory Reset / Re-Ownership, this is expected on first boot
until you generate a new HOTP/TOTP secret.

If you have just completed a factory reset, or just reflashed your BIOS,
you should generate a new HOTP/TOTP secret.

If this is the first time the system has booted, you should reset the TPM
and set your own passphrase.

If you have not just reflashed your BIOS, THIS COULD INDICATE TAMPERING!

How would you like to proceed?
EOF
			)
			whiptail_error --title "ERROR: TOTP Generation Failed!" \
				--menu "$totp_menu_text" 0 80 4 \
				'g' ' Generate new HOTP/TOTP secret' \
				'p' ' Reset the TPM' \
				'i' ' Ignore error and continue to main menu' \
				'x' ' Exit to recovery shell' \
				2>/tmp/whiptail || recovery "GUI menu failed"

			option=$(cat /tmp/whiptail)
			case "$option" in
			g)
				if tpm_reset_required; then
					debug_tpm_reset_required_state
					whiptail_error --title 'ERROR: TPM Reset Required' \
						--msgbox "Cannot generate a new TPM-backed TOTP/HOTP secret while TPM state is inconsistent.\n\nReset the TPM first (Options -> TPM/TOTP/HOTP Options -> Reset the TPM)." 0 80
					return 1
				elif gate_reseal_with_integrity_report && (whiptail_warning --title 'Generate new TOTP/HOTP secret' \
					--yesno "This will erase your old secret and replace it with a new one!\n\nDo you want to proceed?" 0 80); then
					if generate_totp_hotp; then
						update_totp || true
						BG_COLOR_MAIN_MENU="normal"
						if grep -q /boot /proc/mounts || mount -o ro /boot 2>/dev/null; then
							# The gate's ignore-missing-boot path skipped signature
							# validation, but /boot is present now.  A reseal re-signs
							# /boot via update_checksums, so the signature must be
							# verified first; detached_kexec_signature_valid returns 1
							# on failure and the reseal is refused here.
							if [ "$GATE_SKIPPED_SIGNATURE_VALIDATION" = "y" ] && ! verify_boot_signature_for_reseal; then
								# Secret was already replaced; refresh display so stale
								# TOTP/HOTP values are not left on screen, then refuse reseal.
								update_totp && update_hotp || true
								return 1
							fi
							reseal_tpm_disk_decryption_key || prompt_missing_gpg_key_action
						else
							# This command is the tail of update_totp(): its status becomes the
							# function's return, consumed by 'update_totp && update_hotp' at the
							# boot body and the menu Refresh path — nonzero skips the HOTP refresh.
							# /boot not mountable on a TPM board: let reseal_tpm_disk_decryption_key
							# apply its own mount/policy (recovery or CONFIG_IGNORE_MISSING_BOOT_DEV).
							# reseal_tpm_disk_decryption_key: 1 on failure, or recovery() (never
							# returns) when /boot is unmountable with the flag unset.
							# prompt_missing_gpg_key_action: 1 when the flag skips it or the user
							# returns to the menu. The trailing [ flag = y ] accepts that 1 so the
							# intentional ignore-mode skip is not surfaced to the caller as a failure.
							# The unverified-reseal refusal moved inside
							# reseal_tpm_disk_decryption_key: it verifies the /boot volume it
							# mounts, so a gate-skipped reseal is refused there without
							# aborting this chain.
							reseal_tpm_disk_decryption_key || prompt_missing_gpg_key_action || { [ "$CONFIG_IGNORE_MISSING_BOOT_DEV" = "y" ] && [ "${RESEAL_SIGNATURE_REFUSED:-n}" != "y" ]; }
						fi
					fi
				fi
				;;
			i)
				skip_to_menu="true"
				return 1
				;;
			# "Reset the TPM" from the TOTP failure whiptail menu.
			# Show the integrity report so the user can see the state,
			# but do not force the investigation / signing path —
			# that would attempt TPM counter operations requiring the
			# current owner password, which is unknown (that is why
			# we are resetting).  reset_tpm() handles everything:
			# new password, counter create, /boot signing, TOTP/HOTP
			# generation, DUK reseal, and reboot.
			p)
				report_integrity_measurements
				if reset_tpm && update_totp && BG_COLOR_MAIN_MENU="normal"; then
					reseal_tpm_disk_decryption_key || prompt_missing_gpg_key_action
				fi
				;;
			x)
				recovery "User requested recovery shell"
				;;
			esac
		else
			INTEGRITY_GATE_REQUIRED="n"
		fi
	fi
}

# Single-shot confirmation of a freshly generated HOTP secret.
#
# unseal-hotp.sh increments the stored counter before it returns the code, so
# the increment is consumed before the check outcome is known.  A failed check
# can therefore leave the stored counter one ahead of the dongle.  When the
# failure proves the dongle never advanced, roll the stored counter back so it
# matches the dongle again.  When the failure is ambiguous (the dongle may
# have matched and advanced before the error), leave the stored counter alone:
# rolling it back could leave it one BEHIND the dongle, which the dongle's
# forward-only look-ahead window cannot recover, while a counter at most one
# ahead is absorbed by the next successful verification.
confirm_hotp_generation() {
	TRACE_FUNC
	local hotp_check_exit hotp_counter_value hotp_fail_reason
	HOTP=$(HEADS_NONFATAL_UNSEAL=y unseal-hotp.sh)
	if [ -z "$HOTP" ]; then
		# unseal-hotp.sh may exit before incrementing, or after a TPM2
		# counter increment whose output could not be written or
		# returned. The stored counter state cannot be confirmed here.
		DEBUG "confirm_hotp_generation: unseal produced no code; counter state unknown"
		hotp_fail_reason="The newly generated HOTP secret could not be unsealed for confirmation.\n\nThe stored counter state could not be confirmed. If verification later fails, the HOTP look-ahead window will absorb a single counter advance on the next successful verification, or regenerate the HOTP secret."
	else
		hotp_verification check "$HOTP" >/dev/null 2>&1
		hotp_check_exit=$?
		case "$hotp_check_exit" in
		0)
			HOTP="Success"
			BG_COLOR_MAIN_MENU="normal"
			return 0
			;;
		# The dongle provably did not advance: the code was never
		# delivered (1, 7, 100), rejected before verification (2, 5, 6),
		# or compared without a match (4).
		1 | 2 | 4 | 5 | 6 | 7 | 100)
			WARN "confirm_hotp_generation: check exit $hotp_check_exit; dongle did not advance"
			if hotp_counter_value="$(HEADS_NONFATAL_UNSEAL=y read_hotp_counter)" &&
				decrement_hotp_counter "$hotp_counter_value"; then
				hotp_fail_reason="The confirmation check of the newly generated HOTP secret failed, but the stored counter was rolled back to stay in sync with the $DONGLE_BRAND."
			else
				if [ "$CONFIG_TPM" = "y" ] && [ "$CONFIG_TPM2_TOOLS" != "y" ]; then
					hotp_fail_reason="The confirmation check of the newly generated HOTP secret failed. The stored counter could not be rolled back and its state is unknown; if verification later fails, the HOTP look-ahead window will absorb a single counter advance on the next successful verification, or regenerate the HOTP secret."
				else
					hotp_fail_reason="The confirmation check of the newly generated HOTP secret failed. The stored counter could not be rolled back and is one step ahead of the $DONGLE_BRAND; its look-ahead window will absorb the difference on the next successful verification."
				fi
			fi
			;;
		*)
			# Exit 3 (unknown error), 8 (connection lost during the
			# process), or anything else: the dongle may have matched
			# and advanced.
			WARN "confirm_hotp_generation: check exit $hotp_check_exit; dongle state unknown"
			hotp_fail_reason="The confirmation check of the newly generated HOTP secret could not be completed. The $DONGLE_BRAND may or may not have advanced its counter, so the stored counter was left unchanged; it is either in sync or one step ahead, and the look-ahead window will absorb the difference on the next successful verification."
			;;
		esac
	fi
	HOTP="Unverified"
	BG_COLOR_MAIN_MENU="warning"
	whiptail_warning --title "HOTP Confirmation Failed" \
		--msgbox "$hotp_fail_reason\n\nVerify again with 'Refresh TOTP/HOTP' in the main menu. If verification keeps failing, generate a new TOTP/HOTP secret (Options -> TPM/TOTP/HOTP Options -> Generate new TOTP/HOTP secret)." 0 80
	return 1
}

update_hotp() {
	TRACE_FUNC
	HOTP="Unverified"
	if [ ! -x /bin/hotp_verification ]; then
		HOTP='N/A'
		return
	fi

	local hotp_token_info

	if [ "$CONFIG_TPM" != "y" ] && ! grep -q /boot /proc/mounts; then
		# A /boot entry can exist without being mounted (for example
		# after a failed boot-device change in config-gui, which unmounts
		# /boot before switching devices, or after declining the mount
		# prompt), so try a noninteractive read-only mount before
		# treating the counter as inaccessible.
		if ! mount -o ro /boot 2>/dev/null; then
			# No TPM and no accessible /boot: the HOTP counter lives
			# in a /boot file, so no code can be obtained on this
			# board. Report HOTP as Unverified instead of asking for a
			# dongle retry that cannot succeed.
			DEBUG "update_hotp: no TPM and /boot not mountable; reporting HOTP as Unverified"
			HOTP="Unverified"
			BG_COLOR_MAIN_MENU="warning"
			return
		fi
	fi

	# Ensure dongle is present; capture info for PIN counter display
	STATUS "Checking $DONGLE_BRAND presence"
	if ! hotp_token_info="$(hotp_verification info)"; then
		if [ "$skip_to_menu" = "true" ]; then
			return 1 # Already asked to skip to menu from a prior error
		fi
		if ! whiptail_warning \
			--title "WARNING: Please Insert Your $DONGLE_BRAND" \
			--yes-button "Retry" --no-button "Skip" \
			--yesno "Your $DONGLE_BRAND was not detected.\n\nPlease insert your $DONGLE_BRAND" 0 80; then
			HOTP="Error checking code, Insert $DONGLE_BRAND and retry"
			BG_COLOR_MAIN_MENU="warning"
			return
		fi
		if ! hotp_token_info="$(hotp_verification info)"; then
			HOTP="Error checking code, Insert $DONGLE_BRAND and retry"
			BG_COLOR_MAIN_MENU="warning"
			return
		fi
	fi

	# Show dongle firmware version with color coding so users know when to upgrade
	hotpkey_fw_display "$hotp_token_info" "$DONGLE_BRAND"

	# Obtain HOTP secret once; if this fails don't proceed at all
	HOTP=$(HEADS_NONFATAL_UNSEAL=y unseal-hotp.sh)
	if [ -z "$HOTP" ]; then
		if [ "$CONFIG_TPM" = "y" ]; then
			WARN "Unable to unseal HOTP secret from TPM"
			HOTP="Error checking code, Insert $DONGLE_BRAND and retry"
		else
			WARN "Unable to obtain HOTP secret"
			HOTP="Error checking HOTP code"
		fi
		BG_COLOR_MAIN_MENU="warning"
		return
	fi

	check_hotp_code "$HOTP"
}

# Verify the HOTP code passed in $1, which update_hotp obtained from the
# single unseal of this check cycle. The retry option below re-enters this
# function with the same code instead of re-running the unseal: unseal-hotp.sh
# increments the stored counter before the caller ever checks the code, so a
# re-unseal per retry would advance the stored counter without a matching
# dongle advance and desynchronize the pair (issue #2286).
check_hotp_code() {
	TRACE_FUNC
	local hotp_exit attempt

	# On a retry entry HOTP holds the "Error checking code" status string;
	# restore the code so the loop below verifies it instead.
	HOTP="$1"

	# Try HOTP check up to 3 times.
	# Retries handle transient USB/timing failures; a definitive code mismatch
	# (exit 4 or 7) breaks immediately since the same code won't verify again.
	# PIN retry count is shown only before a retry so normal boots stay silent.
	for attempt in 1 2 3; do
		# Don't output HOTP codes to screen, so as to make replay attacks harder
		STATUS "Verifying HOTP code"
		hotp_verification check "$HOTP" >/tmp/hotp_check 2>&1
		hotp_exit=$?
		if [ "$hotp_exit" -ne 0 ]; then
			DEBUG "hotp_verification check failed (attempt $attempt/3, exit $hotp_exit): $(tr '\n' ' ' </tmp/hotp_check 2>/dev/null)"
		fi
		# NK3 reports an unconfigured slot as RET_SLOT_NOT_CONFIGURED (exit 3);
		# detect by output so we can use the existing slot-not-programmed path.
		if [ "$hotp_exit" -eq 3 ] && grep -qi "slot.*not configured\|slot not programmed" /tmp/hotp_check 2>/dev/null; then
			DEBUG "HOTP exit 3 indicates NK3 slot not configured; remapping to slot-not-programmed path"
			hotp_exit=6
		fi
		case "$hotp_exit" in
		0)
			HOTP="Success"
			BG_COLOR_MAIN_MENU="normal"
			STATUS_OK "HOTP code verified"
			return
			;;
		4 | 7) # 4: code incorrect, 7: not a valid HOTP code — no point retrying same code
			WARN "HOTP verification returned invalid code (attempt $attempt/3, exit $hotp_exit)"
			HOTP="Invalid code"
			BG_COLOR_MAIN_MENU="error"
			break
			;;
		6) # EXIT_SLOT_NOT_PROGRAMMED — sealing was never completed or failed mid-way
			DEBUG "HOTP verification indicates slot not configured/programmed (exit $hotp_exit)"
			INTEGRITY_GATE_REQUIRED="y"
			HOTP="HOTP slot not configured"
			BG_COLOR_MAIN_MENU="warning"
			break
			;;
		8) # ambiguous delivery: dongle may have accepted the code and advanced its counter
			DEBUG "HOTP check exit 8 (ambiguous delivery) on attempt $attempt/3; not resubmitting same code"
			HOTP="Ambiguous delivery, reconnect $DONGLE_BRAND and refresh"
			BG_COLOR_MAIN_MENU="warning"
			break
			;;
		3) # unknown dongle state: host could not read the dongle response after sending;
			# the code may or may not have been delivered, so do not resubmit the same code
			DEBUG "HOTP check exit 3 (unknown dongle state) on attempt $attempt/3; not resubmitting same code"
			HOTP="Ambiguous delivery, reconnect $DONGLE_BRAND and refresh"
			BG_COLOR_MAIN_MENU="warning"
			break
			;;
		1) # transient/connection errors: retry in case of USB/timing glitch
			DEBUG "HOTP check exit $hotp_exit (transient) on attempt $attempt/3"
			if [ "$attempt" -lt 3 ]; then
				WARN "HOTP check failed (attempt $attempt/3, exit $hotp_exit), retrying"
			else
				WARN "HOTP check failed after 3 attempts (exit $hotp_exit)"
				HOTP="Error checking code, Insert $DONGLE_BRAND and retry"
				BG_COLOR_MAIN_MENU="warning"
			fi
			;;
		*)
			# Definitive or unknown nonzero exit (wrong PIN, bad params, unsupported command, etc.).
			# Retrying the same code will not change the result.
			WARN "HOTP check failed (exit $hotp_exit), not retrying"
			HOTP="Error checking code, Insert $DONGLE_BRAND and retry"
			BG_COLOR_MAIN_MENU="warning"
			break
			;;
		esac
	done

	if [[ "$HOTP" = "HOTP slot not configured" ]]; then
		WARN "$DONGLE_BRAND HOTP slot is not configured"
		if [ "$CONFIG_TPM" = "y" ]; then
			STATUS "Verify TOTP against your phone to confirm TPM is intact, then press Escape to continue"
			show_totp_until_esc
			whiptail_warning --title "HOTP Not Configured" \
				--menu "The HOTP slot on your $DONGLE_BRAND is not configured.\n\nThis can happen if HOTP sealing was interrupted (connection error, dongle removed during setup).\n\nPlease generate a new TOTP/HOTP secret to configure it." 0 80 2 \
				'g' ' Generate new TOTP/HOTP secret' \
				'x' ' Exit to recovery shell' \
				2>/tmp/whiptail || recovery "GUI menu failed"
		else
			STATUS "HOTP code unavailable"
			whiptail_warning --title "HOTP code unavailable" \
				--menu "The HOTP code is not available.\n\nIf you have just completed a factory reset or reflashed BIOS, generate a new HOTP secret.\n\nIf you did not just reset or reflash, this could indicate firmware tampering. HOTP is the firmware integrity check on this board." 0 80 2 \
				'g' ' Generate new TOTP/HOTP secret' \
				'x' ' Exit to recovery shell' \
				2>/tmp/whiptail || recovery "GUI menu failed"
		fi

		option=$(cat /tmp/whiptail)
		case "$option" in
		g)
			if gate_reseal_with_integrity_report && (whiptail_warning --title 'Generate new TOTP/HOTP secret' \
				--yesno "This will erase your old secret and replace it with a new one!\n\nDo you want to proceed?" 0 80); then
				if generate_totp_hotp; then
					if [ "$CONFIG_TPM" = "y" ]; then
						update_totp || true
						confirm_hotp_generation
						if grep -q /boot /proc/mounts || mount -o ro /boot 2>/dev/null; then
							# The gate's ignore-missing-boot path skipped signature
							# validation, but /boot is present now.  A reseal re-signs
							# /boot via update_checksums, so the signature must be
							# verified first; detached_kexec_signature_valid returns 1
							# on failure and the reseal is refused here.
							if [ "$GATE_SKIPPED_SIGNATURE_VALIDATION" = "y" ] && ! verify_boot_signature_for_reseal; then
								# Secret was already replaced; refresh display so stale
								# TOTP/HOTP values are not left on screen, then refuse reseal.
								update_totp && update_hotp || true
								return 1
							fi
							reseal_tpm_disk_decryption_key || prompt_missing_gpg_key_action
							# Keep /boot mounted read-only so future TPMTOTP
							# updates don't fail if reseal fails, we tried
							mount -o ro,remount /boot
						elif [ "$CONFIG_IGNORE_MISSING_BOOT_DEV" != "y" ]; then
							# Mount failed; let the helper retry and apply recovery policy.
							reseal_tpm_disk_decryption_key || prompt_missing_gpg_key_action
						fi
					else
						confirm_hotp_generation
					fi
				fi
			fi
			;;
		x)
			recovery "User requested recovery shell"
			;;
		esac
		return
	elif [[ "$HOTP" = "Invalid code" ]]; then
		INTEGRITY_GATE_REQUIRED="y"
		if [ "$CONFIG_TPM" = "y" ]; then
			STATUS "HOTP failed - verify TOTP against your phone to confirm TPM integrity, then press Escape to continue"
			show_totp_until_esc
			local hotp_error_msg
			hotp_error_msg="ERROR: $CONFIG_BRAND_NAME couldn't validate the HOTP code.\n\nIf you just reflashed your BIOS, you should generate a new TOTP/HOTP secret.\n\nIf you have not just reflashed your BIOS, THIS COULD INDICATE TAMPERING!\n\nHow would you like to proceed?"
			whiptail_error --title "ERROR: HOTP Validation Failed!" \
				--menu "$hotp_error_msg" 0 80 3 \
				'g' ' Generate new TOTP/HOTP secret' \
				'i' ' Ignore error and continue to main menu' \
				'x' ' Exit to recovery shell' \
				2>/tmp/whiptail || recovery "GUI menu failed"

			option=$(cat /tmp/whiptail)
			case "$option" in
			g)
				if gate_reseal_with_integrity_report && (whiptail_warning --title 'Generate new TOTP/HOTP secret' \
					--yesno "This will erase your old secret and replace it with a new one!\n\nDo you want to proceed?" 0 80); then
					if generate_totp_hotp; then
						update_totp || true
						confirm_hotp_generation
						if grep -q /boot /proc/mounts || mount -o ro /boot 2>/dev/null; then
							# The gate's ignore-missing-boot path skipped signature
							# validation, but /boot is present now.  A reseal re-signs
							# /boot via update_checksums, so the signature must be
							# verified first; detached_kexec_signature_valid returns 1
							# on failure and the reseal is refused here.
							if [ "$GATE_SKIPPED_SIGNATURE_VALIDATION" = "y" ] && ! verify_boot_signature_for_reseal; then
								# Secret was already replaced; refresh display so stale
								# TOTP/HOTP values are not left on screen, then refuse reseal.
								update_totp && update_hotp || true
								return 1
							fi
							reseal_tpm_disk_decryption_key || prompt_missing_gpg_key_action
						else
							# /boot not mountable on a TPM board: let reseal_tpm_disk_decryption_key
							# apply its own mount/policy (recovery with the flag unset, a documented
							# return 1 under CONFIG_IGNORE_MISSING_BOOT_DEV). No caller consumes this
							# status on this path, so no acceptance tail is needed.
							# The unverified-reseal refusal moved inside
							# reseal_tpm_disk_decryption_key: it verifies the /boot volume it
							# mounts, so a gate-skipped reseal is refused there without
							# running the signature check against an unmounted directory.
							reseal_tpm_disk_decryption_key || prompt_missing_gpg_key_action
						fi
					fi
				fi
				;;
			i)
				return 1
				;;
			x)
				recovery "User requested recovery shell"
				;;
			esac
		else
			STATUS "HOTP validation failed - on a no-TPM board HOTP is the firmware integrity check"
			local hotp_error_msg
			hotp_error_msg="ERROR: $CONFIG_BRAND_NAME couldn't validate the HOTP code.\n\nIf you just reflashed your BIOS or completed OEM Factory Reset, generate a new HOTP secret.\n\nIf you did not just reset or reflash, this could indicate firmware tampering. HOTP is the firmware integrity check on this board.\n\nHow would you like to proceed?"
			whiptail_error --title "ERROR: HOTP Validation Failed!" \
				--menu "$hotp_error_msg" 0 80 3 \
				'g' ' Generate new TOTP/HOTP secret' \
				'i' ' Ignore error and continue to main menu' \
				'x' ' Exit to recovery shell' \
				2>/tmp/whiptail || recovery "GUI menu failed"

			option=$(cat /tmp/whiptail)
			case "$option" in
			g)
				if gate_reseal_with_integrity_report && (whiptail_warning --title 'Generate new TOTP/HOTP secret' \
					--yesno "This will erase your old secret and replace it with a new one!\n\nDo you want to proceed?" 0 80); then
					if generate_totp_hotp; then
						confirm_hotp_generation
					fi
				fi
				;;
			i)
				return 1
				;;
			x)
				recovery "User requested recovery shell"
				;;
			esac
		fi
	elif [[ "$HOTP" = "Ambiguous delivery"* ]]; then
		INTEGRITY_GATE_REQUIRED="y"
		DEBUG "HOTP ambiguous delivery path: guiding user to reconnect and refresh without resubmitting same code"
		if [ "$CONFIG_TPM" = "y" ]; then
			STATUS "HOTP verification response was ambiguous - verify TOTP against your phone to confirm TPM integrity, then press Escape to continue"
			show_totp_until_esc
		else
			STATUS "HOTP verification response was ambiguous - reconnect your $DONGLE_BRAND and refresh HOTP from the main menu"
		fi
		whiptail_warning --title "HOTP Verification Ambiguous" \
			--menu "The $DONGLE_BRAND response was lost during verification.\n\nThe dongle may have already accepted the code, so this code will not be retried.\n\nReconnect your $DONGLE_BRAND, then select Refresh TOTP/HOTP from the main menu to check the current status." 0 80 2 \
			'i' ' Return to main menu (refresh HOTP there)' \
			'x' ' Exit to recovery shell' \
			2>/tmp/whiptail || recovery "GUI menu failed"
		option=$(cat /tmp/whiptail)
		case "$option" in
		i) ;; # new check cycle via main menu Refresh; do not resubmit this code
		x)
			recovery "User requested recovery shell"
			;;
		esac
	elif [[ "$HOTP" = "Error checking code"* ]]; then
		INTEGRITY_GATE_REQUIRED="y"
		if [ "$CONFIG_TPM" = "y" ]; then
			DEBUG "HOTP definite pre-delivery failure path: allowing same-code retry"
			STATUS "HOTP verification failed after 3 retries - verify TOTP against your phone to confirm TPM integrity, then press Escape to continue"
			show_totp_until_esc
			whiptail_warning --title "HOTP Verification Failed" \
				--menu "The $DONGLE_BRAND could not be verified after multiple attempts.\n\nThis may indicate a USB connection issue or dongle problem.\n\nPlease insert your $DONGLE_BRAND and try again, or verify TOTP to continue." 0 80 2 \
				'r' ' Retry HOTP verification' \
				'i' ' Ignore and continue to main menu' \
				2>/tmp/whiptail || recovery "GUI menu failed"
			option=$(cat /tmp/whiptail)
			case "$option" in
			r) check_hotp_code "$1" ;;
			i) INTEGRITY_GATE_REQUIRED="n" ;;
			esac
		else
			STATUS "HOTP verification failed after 3 retries (exit $hotp_exit) - on a no-TPM board HOTP is the firmware integrity check"
			whiptail_warning --title "HOTP Verification Failed" \
				--menu "The $DONGLE_BRAND could not be verified after multiple attempts.\n\nIf you just completed OEM Factory Reset, generate a new HOTP secret.\n\nIf you did not just reset or reflash, this could indicate firmware tampering. HOTP is the firmware integrity check on this board." 0 80 2 \
				'g' ' Generate new TOTP/HOTP secret' \
				'i' ' Ignore and continue to main menu' \
				2>/tmp/whiptail || recovery "GUI menu failed"
			option=$(cat /tmp/whiptail)
			case "$option" in
			g)
				if gate_reseal_with_integrity_report && (whiptail_warning --title 'Generate new TOTP/HOTP secret' \
					--yesno "This will erase your old secret and replace it with a new one!\n\nDo you want to proceed?" 0 80); then
					if generate_totp_hotp; then
						confirm_hotp_generation
					fi
				fi
				;;
			i) INTEGRITY_GATE_REQUIRED="n" ;;
			esac
		fi
	else
		INTEGRITY_GATE_REQUIRED="n"
	fi
}

clean_boot_check() {
	TRACE_FUNC
	# assume /boot mounted
	if ! grep -q /boot /proc/mounts; then
		return
	fi

	# check for any kexec files in /boot
	kexec_files=$(find /boot -name kexec*.txt)
	[ ! -z "$kexec_files" ] && return

	#check for GPG key in keyring
	GPG_KEY_COUNT=$(gpg -k 2>/dev/null | wc -l)
	[ $GPG_KEY_COUNT -ne 0 ] && return

	# check for USB security token
	if [ -x /bin/hotp_verification ]; then
		if ! gpg --card-status >/dev/null; then
			return
		fi
	fi

	# OS is installed, no kexec files present, no GPG keys in keyring, security token present
	# prompt user to run OEM factory reset or reprovision from key backup
	whiptail_error --title 'Clean Boot Detected' \
		--menu "Clean boot detected: OS installed, no boot signatures, and no GPG keys in the keyring.\n\nHow would you like to proceed?" 0 80 4 \
		'F' ' OEM Factory Reset / Re-Ownership' \
		'K' ' Reprovision USB Security dongle from GPG key backup' \
		'i' ' Ignore and continue to main menu' \
		'x' ' Exit to recovery shell' \
		2>/tmp/whiptail || return
	option=$(cat /tmp/whiptail)
	case "$option" in
	F)
		oem-factory-reset.sh "Clean Boot Detected - Perform OEM Factory Reset / Re-Ownership?"
		;;
	K)
		reprovision_smartcard_from_backup
		;;
	x)
		recovery "User requested recovery shell"
		;;
	i | *)
		;;
	esac
}

check_gpg_key() {
	TRACE_FUNC
	GPG_KEY_COUNT=$(gpg -k 2>/dev/null | wc -l)
	if [ $GPG_KEY_COUNT -eq 0 ]; then
		BG_COLOR_MAIN_MENU="error"
		if [ "$skip_to_menu" = "true" ]; then
			return 1 # Already asked to skip to menu from a prior error
		fi
		local gpg_error_msg
		gpg_error_msg="ERROR: $CONFIG_BRAND_NAME couldn't find any GPG keys in your keyring.\n\nIf this is the first time the system has booted, you should add a public GPG key to the BIOS now.\n\nIf you just reflashed a new BIOS, you'll need to add at least one public key to the keyring.\n\nIf you have not just reflashed your BIOS, THIS COULD INDICATE TAMPERING!\n\nHow would you like to proceed?"
		whiptail_error --title "ERROR: GPG keyring empty!" \
			--menu "$gpg_error_msg" 0 80 5 \
			'g' ' Add a GPG key to the running BIOS' \
			'F' ' OEM Factory Reset / Re-Ownership' \
			'K' ' Reprovision USB Security dongle from GPG key backup' \
			'i' ' Ignore error and continue to main menu' \
			'x' ' Exit to recovery shell' \
			2>/tmp/whiptail || recovery "GUI menu failed"

		option=$(cat /tmp/whiptail)
		case "$option" in
		g)
			gpg-gui.sh && BG_COLOR_MAIN_MENU="normal"
			;;
		i)
			skip_to_menu="true"
			return 1
			;;
		F)
			oem-factory-reset.sh
			;;
		K)
			reprovision_smartcard_from_backup && BG_COLOR_MAIN_MENU="normal"
			;;

		x)
			recovery "User requested recovery shell"
			;;
		esac
	fi
}

prompt_auto_default_boot() {
	TRACE_FUNC
	if pause_automatic_boot; then
		STATUS "Attempting default boot"
		attempt_default_boot
	fi
}

show_main_menu() {
	TRACE_FUNC
	date=$(date "+%Y-%m-%d %H:%M:%S %Z")
	whiptail_type $BG_COLOR_MAIN_MENU --title "$MAIN_MENU_TITLE" \
		--menu "$date\nTOTP: $TOTP | HOTP: $HOTP" 0 80 10 \
		'd' ' Default boot' \
		'r' ' Refresh TOTP/HOTP' \
		'o' ' Options -->' \
		's' ' System Info' \
		'p' ' Power Off' \
		2>/tmp/whiptail || recovery "GUI menu failed"

	option=$(cat /tmp/whiptail)
	case "$option" in
	d)
		attempt_default_boot
		;;
	r)
		update_totp && update_hotp
		;;
	o)
		show_options_menu
		;;
	s)
		show_system_info
		;;
	p)
		poweroff.sh
		;;
	esac
}

show_options_menu() {
	TRACE_FUNC
	local menu_options=(
		'b' ' Boot Options -->' \
		't' ' TPM/TOTP/HOTP Options -->' \
		'i' ' Investigate integrity discrepancies -->' \
		'h' ' Change system time' \
		'u' ' Update checksums and sign all files in /boot' \
		'c' ' Change configuration settings -->' \
		'f' ' Flash/Update the BIOS -->' \
	)

	if [ "$CONFIG_NVMUTIL" = "y" ] && [ "$CONFIG_IFDTOOL" = "y" ]; then
	      menu_options+=('m' ' Ethernet MAC address randomization -->')
	fi

	menu_options+=(
		'g' ' GPG Options -->' \
		'F' ' OEM Factory Reset / Re-Ownership -->' \
		'C' ' Reencrypt LUKS container -->' \
		'P' ' Change LUKS Disk Recovery Key passphrase ->' \
		'R' ' Check/Update file hashes on root disk -->' \
		'x' ' Exit to recovery shell' \
		'r' ' <-- Return to main menu' \
	)

	whiptail_type $BG_COLOR_MAIN_MENU --title "$CONFIG_BRAND_NAME Options" \
		--menu "" 0 80 10 \
		"${menu_options[@]}" \
		2>/tmp/whiptail || recovery "GUI menu failed"

	option=$(cat /tmp/whiptail)
	case "$option" in
	b)
		show_boot_options_menu
		;;
	t)
		show_tpm_totp_hotp_options_menu
		;;
	i)
		investigate_integrity_discrepancies
		;;
	h)
		change-time.sh
		;;
	u)
		prompt_update_checksums
		;;
	c)
		config-gui.sh
		;;
	f)
		flash-gui.sh
		;;
	m)
		mac_randomization_options_menu
		;;
	g)
		gpg-gui.sh
		;;
	F)
		oem-factory-reset.sh
		;;
	C)
		luks_reencrypt
		luks_secrets_cleanup
		;;
	P)
		luks_change_passphrase
		luks_secrets_cleanup
		;;
	R)
		root-hashes-gui.sh
		;;
	x)
		recovery "User requested recovery shell"
		;;
	r) ;;
	esac
}

show_boot_options_menu() {
	TRACE_FUNC
	whiptail_type $BG_COLOR_MAIN_MENU --title "Boot Options" \
		--menu "Select A Boot Option" 0 80 10 \
		'm' ' Show OS boot menu' \
		'u' ' USB boot' \
		'i' ' Ignore tampering and force a boot (Unsafe!)' \
		'r' ' <-- Return to main menu' \
		2>/tmp/whiptail || recovery "GUI menu failed"

	option=$(cat /tmp/whiptail)
	case "$option" in
	m)
		# select a kernel from the menu
		select_os_boot_option
		;;
	u)
		BG_COLOR_MAIN_MENU="normal"
		exec /bin/usb-init.sh
		;;
	i)
		force_unsafe_boot
		;;
	r) ;;
	esac
}

show_tpm_totp_hotp_options_menu() {
	TRACE_FUNC
	# The generate entry needs a TPM or a readable ROM (CONFIG_FLASH_OPTIONS)
	# plus /bin/hotp_verification for the no-TPM secret derivation, and reset needs a TPM.
	local gen_entry=()
	local reset_entry=()
	if [ "$CONFIG_TPM" = "y" ] || { [ -n "$CONFIG_FLASH_OPTIONS" ] && [ -x /bin/hotp_verification ]; }; then
		gen_entry=('g' ' Generate new TOTP/HOTP secret')
	fi
	if [ "$CONFIG_TPM" = "y" ]; then
		reset_entry=('r' ' Reset the TPM')
	fi
	whiptail_type $BG_COLOR_MAIN_MENU --title "TPM/TOTP/HOTP Options" \
		--menu "Select An Option" 0 80 10 \
		"${gen_entry[@]}" \
		"${reset_entry[@]}" \
		't' ' TOTP/HOTP does not match after refresh, troubleshoot' \
		'm' ' <-- Return to main menu' \
		2>/tmp/whiptail || recovery "GUI menu failed"

	option=$(cat /tmp/whiptail)
	case "$option" in
	g)
		if gate_reseal_with_integrity_report && generate_totp_hotp; then
			if [ "$CONFIG_TPM" = "y" ]; then
				if grep -q /boot /proc/mounts || mount -o ro /boot 2>/dev/null; then
					# The gate's ignore-missing-boot path skipped signature
					# validation, but /boot is present now.  A reseal re-signs
					# /boot via update_checksums, so the signature must be
					# verified first; detached_kexec_signature_valid returns 1
					# on failure and the reseal is refused here.
					if [ "$GATE_SKIPPED_SIGNATURE_VALIDATION" = "y" ] && ! verify_boot_signature_for_reseal; then
						# Secret was already replaced; refresh display so stale
						# TOTP/HOTP values are not left on screen, then refuse reseal.
						update_totp && update_hotp || true
						return 1
					fi
					reseal_tpm_disk_decryption_key || prompt_missing_gpg_key_action
				else
					# /boot not mountable on a TPM board: let reseal_tpm_disk_decryption_key
					# apply its own mount/policy (recovery with the flag unset, a documented
					# return 1 under CONFIG_IGNORE_MISSING_BOOT_DEV). No caller consumes this
					# status on this path, so no acceptance tail is needed.
					# The unverified-reseal refusal moved inside
					# reseal_tpm_disk_decryption_key: it verifies the /boot volume it
					# mounts, so a gate-skipped reseal is refused there without
					# running the signature check against an unmounted directory.
					reseal_tpm_disk_decryption_key || prompt_missing_gpg_key_action
				fi
			fi
			# If reseal did not reboot (no LUKS devices), refresh display so
			# the user sees the new TOTP/HOTP state without a manual 'r'
			update_totp && update_hotp || true
		fi
		;;
	# "Reset the TPM" from the TPM/TOTP/HOTP options whiptail menu.
	# Show the integrity report so the user can see the state,
	# but do not force the investigation / signing path —
	# that would attempt TPM counter operations requiring the
	# current owner password, which is unknown (that is why
	# we are resetting).  reset_tpm() handles everything:
	# new password, counter create, /boot signing, TOTP/HOTP
	# generation, DUK reseal, and reboot.
	r)
		report_integrity_measurements
		if reset_tpm; then
			reseal_tpm_disk_decryption_key || prompt_missing_gpg_key_action
		fi
		;;
	t)
		prompt_totp_mismatch
		;;
	m) ;;
	esac
}

prompt_totp_mismatch() {
	TRACE_FUNC
	if (whiptail_warning --title "TOTP/HOTP code mismatched" \
		--yesno "TOTP/HOTP code mismatches could indicate TPM tampering or clock drift.\n\nThe current UTC time is: $(date "+%Y-%m-%d %H:%M:%S")\nIf this is incorrect, set the correct time and check TOTP/HOTP again.\n\nDo you want to change the time?" 0 80); then
		change-time.sh
	fi
}

reset_tpm() {
	TRACE_FUNC
	if [ "$CONFIG_TPM" = "y" ]; then
		if (whiptail_warning --title 'Reset the TPM' \
			--yesno "This will clear the TPM and replace its Owner passphrase with a new one!\n\nDo you want to proceed?" 0 80); then

			if ! prompt_new_owner_password; then
				INPUT "Press Enter to return to the menu..."
				return 1
			fi

			# Verify TPM reset succeeded before proceeding to counter
			# creation, signing, TOTP generation, and DUK resealing.
			# A failed reset would leave the TPM in an inconsistent state
			# (old passphrase with unknown PCRs), causing confusing errors
			# downstream.  Show the actual error to the user and return
			# to the menu.
			local reset_err_file=$(mktemp)
			if ! tpmr.sh reset "$tpm_owner_passphrase" >"$reset_err_file" 2>&1; then
				ERROR=$(tail -n 1 "$reset_err_file" | fold -s)
				rm -f "$reset_err_file"
				whiptail_error --title 'ERROR' \
					--msgbox "Error resetting TPM:\n\n${ERROR}" 0 80
				return 1
			fi

			# now that the TPM is reset, remove invalid TPM counter files
			if mount_boot; then
				mount -o rw,remount /boot
				rm -f /boot/kexec_rollback.txt

				# create Heads TPM counter before any others
				check_tpm_counter /boot/kexec_rollback.txt "" "$tpm_owner_passphrase" ||
					DIE "Unable to find/create tpm counter"

				TRACE_FUNC

				TPM_COUNTER=$(cut -d: -f1 </tmp/counter)
				DEBUG "TPM_COUNTER: $TPM_COUNTER"
				#TPM_COUNTER can be empty

				increment_tpm_counter "$TPM_COUNTER" "$tpm_owner_passphrase" ||
					DIE "Unable to increment tpm counter"

				DO_WITH_DEBUG sha256sum /tmp/counter-$TPM_COUNTER >/boot/kexec_rollback.txt ||
					DIE "Unable to create rollback file"

				TRACE_FUNC
				# As a countermeasure for existing primary handle hash, we will now force sign /boot without it.
				# The DUK seal always includes PCR 5; it binds the live value when extra
				# kernel modules are expected and the zeroed future value otherwise.
				# The TOTP/HOTP shared secret (PCRs
				# 0,1,2,3,4,7) is sealed by seal-totp.sh; HOTP unseals that shared
				# secret and seals nothing of its own. GPG card needs USB to be
				# enabled first.
				STATUS "Preparing USB and GPG signing key access for /boot signing"
				# A new TPM reset re-signs /boot, so a stale signature refusal from a
				# prior reseal must not suppress the missing-key recovery menu here.
				RESEAL_SIGNATURE_REFUSED="n"
				enable_usb
				if wait_for_gpg_card; then
					STATUS_OK "USB initialized and GPG card is accessible for /boot signing"
				else
					WARN "GPG card was not accessible during /boot signing preparation; retrying through key checks"
				fi
				while true; do
					GPG_KEY_COUNT=$(gpg -K 2>/dev/null | wc -l)
					if [ "$GPG_KEY_COUNT" -eq 0 ]; then
						prompt_missing_gpg_key_action || return 1
						wait_for_gpg_card || true
					else
						if ! update_checksums; then
							whiptail_error --title 'ERROR' \
								--msgbox "Failed to update checksums / sign default config" 0 80
							return 1
						fi
						break
					fi
				done
				mount -o ro,remount /boot
			fi

			# Reset completed and reseal prerequisites were rebuilt.
			# Clear stale preflight marker before generating fresh TOTP/HOTP.
			clear_tpm_reset_required

			if ! generate_totp_hotp "$tpm_owner_passphrase"; then
				return 1
			fi

			if [ -s /boot/kexec_key_devices.txt ] || [ -s /boot/kexec_key_lvm.txt ]; then
				reseal_tpm_disk_decryption_key || prompt_missing_gpg_key_action
			fi
			/bin/reboot.sh
		fi
	fi
}

select_os_boot_option() {
	TRACE_FUNC
	if ! mount_boot; then
		whiptail_warning --title 'Ignore missing boot dev enabled' --msgbox "Ignore Missing Boot Dev is Enabled.\nNo boot device found.\n\nPress OK to return to the Main Menu" 0 80
		return
	fi
	if verify_global_hashes; then
		DO_WITH_DEBUG kexec-select-boot.sh -m -b /boot -c "grub.cfg" -g
	fi
}

# Verify global hashes and boot the saved default; only a genuine failure reaches recovery.
attempt_default_boot() {
	TRACE_FUNC
	if ! mount_boot || ! verify_global_hashes; then
		return
	fi
	DEFAULT_FILE=$(find /boot/kexec_default.*.txt 2>/dev/null | head -1)
	if [ -r "$DEFAULT_FILE" ]; then
		TRACE_FUNC
		DO_WITH_DEBUG kexec-select-boot.sh -b /boot -c "grub.cfg" -g
		status=$?
		if [ "$status" -ne 0 ] && [ "$status" -ne 3 ]; then
			recovery "Failed default boot (exit $status)"
		fi
	elif (prompt_load_boot_options_menu); then
		TRACE_FUNC
		DO_WITH_DEBUG kexec-select-boot.sh -m -b /boot -c "grub.cfg" -g
	fi
}

force_unsafe_boot() {
	TRACE_FUNC
	if [ "$CONFIG_RESTRICTED_BOOT" = y ]; then
		whiptail_error --title 'ERROR: Restricted Boot Enabled' --msgbox "Restricted Boot is Enabled, forced boot not allowed.\n\nPress OK to return to the Main Menu" 0 80
		return
	fi
	# Run the menu selection in "force" mode, bypassing hash checks
	if (whiptail_warning --title 'Unsafe Forced Boot Selected!' \
		--yesno "WARNING: You have chosen to skip all tamper checks and boot anyway.\n\nThis is an unsafe option!\n\nDo you want to proceed?" 0 80); then
		if ! mount_boot; then
			whiptail_warning --title 'Ignore missing boot dev enabled' --msgbox "Ignore Missing Boot Dev is Enabled.\nNo boot device found.\n\nPress OK to return to the Main Menu" 0 80
			return
		fi
		kexec-select-boot.sh -m -b /boot -c "grub.cfg" -g -f
	fi
}

mac_randomization_options_menu() {
	TRACE_FUNC
	whiptail_type $BG_COLOR_MAIN_MENU --title "Ethernet MAC randomization" \
		--menu "Select An Option" 0 80 10 \
		'r' 'Generate a fully randomized ethernet MAC address' \
		'i' 'Use a intel based universal pattern (OUI) to generate a random ethernet MAC address' \
		's' 'Show the current ethernet MAC address' \
		'm' ' <-- Return to main menu' \
		2>/tmp/whiptail || recovery "GUI menu failed"

	option=$(cat /tmp/whiptail)
	case "$option" in
	r)
		change_mac "random"
		;;
	i)
		change_mac "intel"
		;;
	s)
		show_mac
		clean_up_mac
		;;
	m) ;;

	esac
}

# Source guard: when _HEADS_TEST=y, only load function definitions, skip main body.
[ -n "$_HEADS_TEST" ] && return 0 2>/dev/null || true

# gui-init start
TRACE_FUNC

if [ -x /bin/hotp_verification ]; then
	# HOTP required by board config, always detect branding
	detect_usb_security_dongle_branding
fi

boot_device_detected="n"
if detect_boot_device; then
	boot_device_detected="y"
	# /boot device with installed OS found
	clean_boot_check
else
	# can't determine /boot device or no OS installed,
	# so fall back to interactive selection
	mount_boot && boot_device_detected="y"
fi

# Fail early on rollback-counter inconsistencies before presenting TOTP/HOTP
# recovery prompts. This avoids guiding users into reseal flows when TPM
# rollback state is already invalid.
rollback_preflight_failed="n"
if [[ "$boot_device_detected" = "y" ]] && ! preflight_rollback_counter_before_reseal /boot/kexec_rollback.txt "" return; then
	rollback_preflight_failed="y"
	BG_COLOR_MAIN_MENU="error"
	preflight_error_msg="$(cat /tmp/rollback_preflight_error 2>/dev/null)"
	if [ -z "$preflight_error_msg" ]; then
		preflight_error_msg="TPM rollback counter state could not be validated."
	fi
	[ -n "$preflight_error_msg" ] && DEBUG "Rollback preflight failure: $preflight_error_msg"

	# Show the actual diagnostic directly so the user knows exactly why.
	# Strip the "Reset TPM from GUI..." action guidance that fail_preflight appends
	# since the menu already offers those actions.
	preflight_reason="${preflight_error_msg%%. Reset TPM from GUI*}"
	[ -z "$preflight_reason" ] && preflight_reason="TPM rollback counter state could not be validated."

	preflight_menu_text=$(
		cat <<EOF
Cannot verify TPM rollback protection.

$preflight_reason

Possible causes:
 - TPM was reset or replaced
 - /boot disk was swapped or restored
 - TPM state tampering occurred

WARNING: If none of the above were intentional, treat /boot as
UNTRUSTED. A disk or TPM swap attack cannot be ruled out.
Verify integrity before trusting any boot files.

Recommended first step:
 - Show integrity report (TOTP/HOTP + /boot)

Choose an action:
EOF
	)
	_preflight_report_shown="n"
	while [ "$rollback_preflight_failed" = "y" ]; do
		# After the user has seen the integrity report, drop the recommendation
		# and mark it shown so oem-factory-reset.sh skips it.
		if [ "$_preflight_report_shown" = "y" ]; then
			_menu_text=$(printf '%s' "$preflight_menu_text" | sed '/^Recommended first step:/,/^$/d')
		else
			_menu_text="$preflight_menu_text"
		fi
		whiptail_error --title 'ERROR: TPM State Inconsistent' \
			--menu "$_menu_text" 26 80 5 \
			'i' ' Show integrity report -->' \
			'o' ' OEM Factory Reset / Re-Ownership -->' \
			'K' ' Reprovision USB Security dongle from GPG key backup' \
			't' ' Reset the TPM' \
			'm' ' Continue to main menu' \
			2>/tmp/whiptail || recovery "GUI menu failed"

		option=$(cat /tmp/whiptail)
		case "$option" in
		i)
			report_integrity_measurements
			_preflight_report_shown="y"
			export INTEGRITY_REPORT_ALREADY_SHOWN=1
			;;
		o)
			INTEGRITY_REPORT_ALREADY_SHOWN=1 oem-factory-reset.sh
			if preflight_rollback_counter_before_reseal /boot/kexec_rollback.txt "" return; then
				rollback_preflight_failed="n"
				BG_COLOR_MAIN_MENU="normal"
			fi
			;;
		K)
			reprovision_smartcard_from_backup
			# Reprovision re-owns the TPM and rewrites kexec_rollback.txt,
			# so unlike before it can actually resolve the preflight
			# failure; re-validate like the o/t arms so a successful run
			# exits this gate instead of looping the error menu.
			if preflight_rollback_counter_before_reseal /boot/kexec_rollback.txt "" return; then
				rollback_preflight_failed="n"
				BG_COLOR_MAIN_MENU="normal"
			fi
			;;
		t)
			if reset_tpm && preflight_rollback_counter_before_reseal /boot/kexec_rollback.txt "" return; then
				rollback_preflight_failed="n"
				BG_COLOR_MAIN_MENU="normal"
			fi
			;;
		m | *)
			break
			;;
		esac
		if [ "$rollback_preflight_failed" = "y" ]; then
			preflight_error_msg="$(cat /tmp/rollback_preflight_error 2>/dev/null)"
			[ -n "$preflight_error_msg" ] && DEBUG "Rollback preflight failure: $preflight_error_msg"
		fi
	done
fi

# detect whether any GPG keys exist in the keyring, if not, initialize that first
if [ "$rollback_preflight_failed" != "y" ]; then
	check_gpg_key
	# Even if GPG init fails, still try to update TOTP/HOTP so the main menu can
	# show the correct status.
	update_totp && update_hotp

	if [ "$HOTP" = "Success" ] && [ -n "$CONFIG_AUTO_BOOT_TIMEOUT" ] && grep -q /boot /proc/mounts; then
		prompt_auto_default_boot
	fi
fi

while true; do
	TRACE_FUNC
	skip_to_menu="false"
	show_main_menu
done

recovery "Something failed during boot"
