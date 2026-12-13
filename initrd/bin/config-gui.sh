#!/bin/bash
#
set -e -o pipefail
. /etc/functions.sh
. /etc/gui_functions.sh
. /tmp/config

TRACE_FUNC

ROOT_HASH_FILE="/boot/kexec_root_hashes.txt"

param=$1

# Read the current ROM; if it fails display an error and exit.
read_rom() {
	/bin/flash.sh -r "$1"
	if [ ! -s "$1" ]; then
		whiptail_error --title 'ERROR: BIOS Read Failed!' \
			--msgbox "Unable to read BIOS" 0 80
		exit 1
	fi
}

while true; do
	if [ ! -z "$param" ]; then
		# use first char from parameter
		menu_choice=${param::1}
		unset param
	else
		# Re-source config because we change it when an option is toggled
		. /tmp/config

		dynamic_config_options=(
			'b' ' Change the /boot device'
		)

		# Options that don't apply to basic mode
		[ "$CONFIG_BASIC" != "y" ] && dynamic_config_options+=(
			'r' ' Clear GPG key(s) and reset all user settings'
			'R' ' Change the root device for hashing'
			'D' ' Change the root directories to hash'
			'B' " $(get_config_display_action "$CONFIG_ROOT_CHECK_AT_BOOT") root check at boot"
			'L' " $(get_config_display_action "$CONFIG_RESTRICTED_BOOT") Restricted Boot"
		)

		# Basic itself is always available (though RB will refuse to enable it)
		dynamic_config_options+=(
			'P' " $(get_config_display_action "$CONFIG_BASIC") $CONFIG_BRAND_NAME Basic Mode"
		)

		# Blob jail is only offered if this is a configuration with the blobs in
		# firmware
		[ "$CONFIG_SUPPORT_BLOB_JAIL" = "y" ] && dynamic_config_options+=(
			'J' " $(get_config_display_action "$CONFIG_USE_BLOB_JAIL") Firmware Blob Jail"
		)

		# Automatic boot
		dynamic_config_options+=(
			'M' " Configure automatic boot"
		)

		# Basic-only options for automatic boot
		[ "$CONFIG_BASIC" = "y" ] && dynamic_config_options+=(
			'A' " $(get_inverted_config_display_action "$CONFIG_BASIC_NO_AUTOMATIC_DEFAULT") automatic default boot option"
			'U' " $(get_config_display_action "$CONFIG_BASIC_USB_AUTOBOOT") USB automatic boot"
		)

		# Automatic power on - requires board support
		[ "$CONFIG_SUPPORT_AUTOMATIC_POWERON" = "y" ] && dynamic_config_options+=(
			'N' " $(get_config_display_action "$CONFIG_AUTOMATIC_POWERON") automatic power-on"
		)

		# Boards with built-in keyboards can support optional USB keyboards as well.
		# Boards that do not have a built-in keyboard/internal keyboard is USB connected export
		# CONFIG_USB_KEYBOARD_REQUIRED=y; this hides the config option and ensures
		# USB keyboard support always loads.
		[ "$CONFIG_USB_KEYBOARD_REQUIRED" != y ] && dynamic_config_options+=(
			'K' " $(get_config_display_action "$CONFIG_USER_USB_KEYBOARD") USB keyboard"
		)

		# Keep an enabled setting visible even if storage support is missing,
		# so it can still be disabled after a firmware change.
		if [ -r /lib/modules/usb-storage.ko ] || [ "$CONFIG_BOOT_USB_STORAGE" = "y" ]; then
			dynamic_config_options+=(
				'S' " $(get_config_display_action "$CONFIG_BOOT_USB_STORAGE") USB storage for /boot"
			)
		fi

		if [[ ${CONFIG_BOOT_USB_STORAGE:-n} == y ]]; then
			dynamic_config_options+=(
				'p' " $(get_config_display_action "$CONFIG_BOOT_USB_REMOVE_PAUSE") pause to remove USB /boot before Xen"
			)
		fi

		# Add keyboard keymap selection option only if loadkeys and keymaps exist
		if [ -x /bin/loadkeys ] && [ -d /usr/lib/kbd/keymaps ]; then
			dynamic_config_options+=(
				'k' ' Change Keyboard Layout'
			)
		fi

		# Debugging option always available
		dynamic_config_options+=(
			'Z' " Configure $CONFIG_BRAND_NAME informational / debug output"
		)

		[ "$CONFIG_FINALIZE_PLATFORM_LOCKING" = "y" ] && dynamic_config_options+=(
			't' ' Deactivate Platform Locking to permit OS write access to firmware'
		)

		dynamic_config_options+=(
			's' ' Save the current configuration to the running BIOS'
			'x' ' Return to Main Menu'
		)

		unset menu_choice
		whiptail_type $BG_COLOR_MAIN_MENU --title "Config Management Menu" \
			--menu "This menu lets you change settings for the current BIOS session.\n\nAll changes will revert after a reboot,\n\nunless you also save them to the running BIOS." 0 80 10 \
			"${dynamic_config_options[@]}" \
			2>/tmp/whiptail || recovery "GUI menu failed"

		menu_choice=$(cat /tmp/whiptail)
	fi

	case "$menu_choice" in
	"t")
		unset CONFIG_FINALIZE_PLATFORM_LOCKING
		replace_config /etc/config.user "CONFIG_FINALIZE_PLATFORM_LOCKING" "n"
		combine_configs
		. /tmp/config
		;;
	"x")
		exit 0
		;;
	"b")
		enable_boot_usb_storage || exit 1
		CURRENT_OPTION="$(load_config_value CONFIG_BOOT_DEV)"
		if ! fdisk -l 2>/dev/null | grep "Disk /dev/" | cut -f2 -d " " | cut -f1 -d ":" >/tmp/disklist.txt; then
			whiptail_error --title 'ERROR: No bootable devices found' \
				--msgbox "    $ERROR\n\n" 0 80
			exit 1
		fi
		# filter out extraneous options
		>/tmp/boot_device_list.txt
		for i in $(cat /tmp/disklist.txt); do
			# remove block device from list if numeric partitions exist, since not bootable
			DEV_NUM_PARTITIONS=$(($(ls -1 $i* | wc -l) - 1))
			if [ ${DEV_NUM_PARTITIONS} -eq 0 ]; then
				echo $i >>/tmp/boot_device_list.txt
			else
				ls $i* | tail -${DEV_NUM_PARTITIONS} >>/tmp/boot_device_list.txt
			fi
		done
		file_selector "/tmp/boot_device_list.txt" \
			"Choose the default /boot device.\n\n${CURRENT_OPTION:+\n\nCurrently set to }$CURRENT_OPTION." \
			"Boot Device Selection"
		if [ "$FILE" == "" ]; then
			return
		else
			SELECTED_FILE=$FILE
		fi

		# unmount /boot if needed
		if grep -q /boot /proc/mounts; then
			umount /boot 2>/dev/null
		fi
		# mount newly selected /boot device
		if ! mount -o ro "$SELECTED_FILE" /boot 2>/tmp/error; then
			ERROR=$(cat /tmp/error)
			whiptail_error --title 'ERROR: unable to mount /boot' \
				--msgbox "    $ERROR\n\n" 0 80
			exit 1
		fi

		set_config /etc/config.user "CONFIG_BOOT_DEV" "$SELECTED_FILE"
		combine_configs
		if [ "${HEADS_REPORT_BOOT_SELECTION:-n}" = y ]; then
			printf 'selected\n' >&3
		fi

		whiptail_type $BG_COLOR_MAIN_MENU --title 'Config change successful' \
			--msgbox "The /boot device was successfully changed to $SELECTED_FILE" 0 80
		;;
	"s")
		read_rom /tmp/config-gui.rom

		replace_rom_file /tmp/config-gui.rom "heads/initrd/etc/config.user" /etc/config.user

		if (whiptail --title 'Update ROM?' \
			--yesno "This will reflash your BIOS with the updated version\n\nDo you want to proceed?" 0 80); then
			/bin/flash.sh /tmp/config-gui.rom
			whiptail_type $BG_COLOR_MAIN_MENU --title 'BIOS Updated Successfully' \
				--msgbox "BIOS updated successfully.\n\nIf your keys have changed, be sure to re-sign all files in /boot\nafter you reboot.\n\nPress Enter to reboot" 0 80
			/bin/reboot.sh
		else
			exit 0
		fi
		;;
	"r")
		# prompt for confirmation
		if (whiptail_warning --title 'Reset Configuration?' \
			--yesno "This will clear all GPG keys, clear boot signatures and checksums,
                  \nreset the /boot device, clear/reset the TPM (if present),
                  \nand reflash your BIOS with the cleaned configuration.
                  \n\nDo you want to proceed?" 0 80); then
			read_rom /tmp/config-gui.rom
			# An internal /boot can still be reset if optional USB setup fails.
			detect_boot_device --normal-boot || exit 1
			mount -o remount,rw /boot
			rm -f /boot/kexec* || true
			mount -o remount,ro /boot

			# Keep the session keyring until /boot is back in read-only mode.
			rm -rf /.gnupg/* || true

			# clear GPG keys and user settings
			for i in $(cbfs.sh -o /tmp/config-gui.rom -l | grep -e "heads/"); do
				cbfs.sh -o /tmp/config-gui.rom -d $i
			done
			# flash cleared ROM
			/bin/flash.sh -c /tmp/config-gui.rom

			# reset TPM if present
			if [ "$CONFIG_TPM" = "y" ]; then
				/bin/tpm-reset.sh
			fi
			whiptail_type $BG_COLOR_MAIN_MENU --title 'Configuration Reset Updated Successfully' \
				--msgbox "Configuration reset and BIOS updated successfully.\n\nPress Enter to reboot" 0 80
			/bin/reboot.sh
		else
			exit 0
		fi
		;;
	"R")
		CURRENT_OPTION="$(load_config_value CONFIG_ROOT_DEV)"
		fdisk -l 2>/dev/null | grep "Disk /dev/" | cut -f2 -d " " | cut -f1 -d ":" >/tmp/disklist.txt
		# filter out extraneous options
		>/tmp/root_device_list.txt
		for i in $(cat /tmp/disklist.txt); do
			# remove block device from list if numeric partitions exist, since not bootable
			DEV_NUM_PARTITIONS=$(($(ls -1 $i* | wc -l) - 1))
			if [ ${DEV_NUM_PARTITIONS} -eq 0 ]; then
				echo $i >>/tmp/root_device_list.txt
			else
				ls $i* | tail -${DEV_NUM_PARTITIONS} >>/tmp/root_device_list.txt
			fi
		done
		file_selector "/tmp/root_device_list.txt" \
			"Choose the default root device.${CURRENT_OPTION:+\n\nCurrently set to }$CURRENT_OPTION." \
			"Root Device Selection"
		if [ "$FILE" == "" ]; then
			break
		else
			SELECTED_FILE=$FILE
		fi

		set_config /etc/config.user "CONFIG_ROOT_DEV" "$SELECTED_FILE"
		combine_configs

		whiptail_type $BG_COLOR_MAIN_MENU --title 'Config change successful' \
			--msgbox "The root device was successfully changed to $SELECTED_FILE" 0 80
		;;
	"D")
		CURRENT_OPTION="$(load_config_value CONFIG_ROOT_DIRLIST)"

		if [ -n "$CURRENT_OPTION" ]; then
			INFO "The current list of directories to hash is $CURRENT_OPTION"
		fi
		INPUT "Enter the new list of directories separated by spaces (empty to cancel):" -r NEW_CONFIG_ROOT_DIRLIST

		# strip any leading forward slashes
		NEW_CONFIG_ROOT_DIRLIST=$(echo $NEW_CONFIG_ROOT_DIRLIST | sed -e 's/^\///;s/ \// /g')

		#check if list empty
		if [ -z "$NEW_CONFIG_ROOT_DIRLIST" ]; then
			whiptail_type $BG_COLOR_MAIN_MENU --title 'Config change canceled' \
				--msgbox "Root device directory change canceled by user" 0 80
			break
		fi

		set_config /etc/config.user "CONFIG_ROOT_DIRLIST" "$NEW_CONFIG_ROOT_DIRLIST"
		combine_configs

		whiptail_type $BG_COLOR_MAIN_MENU --title 'Config change successful' \
			--msgbox "The root directories to hash was successfully changed to:\n$NEW_CONFIG_ROOT_DIRLIST" 0 80
		;;
	"B")
		if [ "$CONFIG_ROOT_CHECK_AT_BOOT" != "y" ]; then
			# Root device and directories must be set to enable this
			if [ -z "$CONFIG_ROOT_DEV" ] || [ -z "$CONFIG_ROOT_DIRLIST" ]; then
				whiptail_error --title 'Root Check Not Configured' \
					--msgbox "Set the root device and directories to hash before enabling this feature." 0 80
			elif (whiptail --title 'Enable Root Hash Check at Boot?' \
				--yesno "This will enable checking root hashes each time you boot.
                    \nDepending on the directories you are checking, this might add
                    \na minute or more to the boot time.
                    \n\nDo you want to proceed?" 0 80); then

				set_user_config "CONFIG_ROOT_CHECK_AT_BOOT" "y"

				# check that root hash file exists
				if [ ! -f ${ROOT_HASH_FILE} ]; then
					if (whiptail --title 'Generate Root Hash File' \
						--yesno "\nNo root hash file exists.
                        \nWould you like to create the initial hash file now?" 0 80); then
						root-hashes-gui.sh -n
					fi
				fi

				whiptail_type $BG_COLOR_MAIN_MENU --title 'Config change successful' \
					--msgbox "The root device will be checked at each boot." 0 80

			fi
		else
			if (whiptail --title 'Disable Root Hash Check at Boot?' \
				--yesno "This will disable checking root hashes each time you boot.
                    \n\nDo you want to proceed?" 0 80); then

				set_user_config "CONFIG_ROOT_CHECK_AT_BOOT" "n"

				whiptail_type $BG_COLOR_MAIN_MENU --title 'Config change successful' \
					--msgbox "The root device will not be checked at each boot." 0 80
			fi
		fi
		;;
	"P")
		if [ "$CONFIG_RESTRICTED_BOOT" = "y" ]; then
			whiptail_error --title 'Restricted Boot Active' \
				--msgbox "Disable Restricted Boot to enable Basic Mode." 0 80
		elif [ "$CONFIG_BASIC" != "y" ]; then
			if (whiptail --title "Enable $CONFIG_BRAND_NAME Basic Mode?" \
				--yesno "This will remove all signature checking on the firmware
                    \nand boot files, and disable use of the Librem Key.
                    \n\nDo you want to proceed?" 0 80); then

				set_user_config "CONFIG_BASIC" "y"

				whiptail_type $BG_COLOR_MAIN_MENU --title 'Config change successful' \
					--msgbox "$CONFIG_BRAND_NAME Basic mode enabled;\nsave the config change and reboot for it to go into effect." 0 80

			fi
		else
			if (whiptail --title "Disable $CONFIG_BRAND_NAME Basic Mode?" \
				--yesno "This will enable all signature checking on the firmware
                    \nand boot files, and enable use of the Librem Key.
                    \n\nDo you want to proceed?" 0 80); then

				set_user_config "CONFIG_BASIC" "n"

				whiptail_type $BG_COLOR_MAIN_MENU --title 'Config change successful' \
					--msgbox "$CONFIG_BRAND_NAME Basic mode has been disabled;\nsave the config change and reboot for it to go into effect." 0 80
			fi
		fi
		;;
	"L")
		if [ "$CONFIG_RESTRICTED_BOOT" != "y" ]; then
			if (whiptail --title 'Enable Restricted Boot Mode?' \
				--yesno "Restricted Boot allows booting:
                    \n* Signed installed OS
                    \n* Signed ISOs from USB
                    \nAll other boot methods are blocked.  Recovery console and firmware updates
                    \nwill be blocked.
                    \nRestricted boot can be disabled at any time.  This resets TOTP/HOTP so it
                    \nis evident that Restricted Boot was disabled.
                    \n
                    \nDo you want to proceed?" 0 80); then

				set_user_config "CONFIG_RESTRICTED_BOOT" "y"

				whiptail_type $BG_COLOR_MAIN_MENU --title 'Config change successful' \
					--msgbox "Restricted Boot mode enabled;\nsave the config change and reboot for it to go into effect." 0 80

			fi
		else
			if (whiptail --title 'Disable Restricted Boot Mode?' \
				--yesno "This will re-enable all boot methods, the recovery console, and firmware
                    \nupdates.
                    \nThis will also erase the TOTP/HOTP secret.
                    \nProceeding will automatically update the boot firmware and reboot!
                    \n\nDo you want to proceed?" 0 80); then

				# Wipe the TPM TOTP/HOTP secret before flashing.  Otherwise, enabling
				# Restricted Boot again might restore the firmware to an identical
				# state, and there would be no evidence that it had been temporarily
				# disabled.
				if ! wipe-totp.sh >/dev/null 2>/tmp/error; then
					ERROR=$(tail -n 1 /tmp/error | fold -s)
					whiptail_error --title 'ERROR: erasing TOTP secret' \
						--msgbox "Erasing TOTP Secret Failed\n\n${ERROR}" 0 80
					exit 1
				fi

				# We can't allow Restricted Boot to be disabled without flashing the
				# firmware - this would allow the use of unrestricted mode without
				# leaving evidence in the firmware.  Disable it by flashing the new
				# config directly.
				FLASH_USER_CONFIG=/tmp/config-gui-config-user
				cp /etc/config.user "$FLASH_USER_CONFIG"
				set_config "$FLASH_USER_CONFIG" "CONFIG_RESTRICTED_BOOT" "n"

				read_rom /tmp/config-gui.rom

				replace_rom_file /tmp/config-gui.rom "heads/initrd/etc/config.user" "$FLASH_USER_CONFIG"

				/bin/flash.sh /tmp/config-gui.rom
				whiptail_type $BG_COLOR_MAIN_MENU --title 'BIOS Updated Successfully' \
					--msgbox "BIOS updated successfully.\n\nIf your keys have changed, be sure to re-sign all files in /boot\nafter you reboot.\n\nPress Enter to reboot" 0 80
				/bin/reboot.sh
			fi
		fi
		;;
	"J")
		if [ "$CONFIG_USE_BLOB_JAIL" != "y" ]; then
			if (whiptail --title 'Enable Firmware Blob Jail?' \
				--yesno "This will enable loading of firmware from flash on each boot
                    \n\nDo you want to proceed?" 0 80); then

				set_user_config "CONFIG_USE_BLOB_JAIL" "y"

				whiptail_type $BG_COLOR_MAIN_MENU --title 'Config change successful' \
					--msgbox "Firmware Blob Jail use has been enabled;\nsave the config change and reboot for it to go into effect." 0 80

			fi
		else
			if (whiptail --title 'Disable Firmware Blob Jail?' \
				--yesno "This will disable loading of firmware from flash on each boot.
                    \n\nDo you want to proceed?" 0 80); then

				set_user_config "CONFIG_USE_BLOB_JAIL" "n"

				whiptail_type $BG_COLOR_MAIN_MENU --title 'Config change successful' \
					--msgbox "Firmware Blob Jail use has been disabled;\nsave the config change and reboot for it to go into effect." 0 80
			fi
		fi
		;;
	"M")
		if [ -z "$CONFIG_AUTO_BOOT_TIMEOUT" ]; then
			current_msg="Automatic boot is currently disabled."
		elif [ "$CONFIG_AUTO_BOOT_TIMEOUT" = 1 ]; then
			current_msg="Currently boots automatically after 1 second."
		else
			current_msg="Currently boots automatically after $CONFIG_AUTO_BOOT_TIMEOUT seconds."
		fi
		whiptail_type $BG_COLOR_MAIN_MENU --title "Automatic Boot" \
			--menu "$CONFIG_BRAND_NAME can boot automatically.  Select the amount of time to wait\nbefore booting.\n\n$current_msg" 0 80 10 \
			"0" "Don't boot automatically" \
			"1" "1 second" \
			"5" "5 seconds" \
			"10" "10 seconds" \
			"C" "Cancel" \
			2>/tmp/whiptail
		new_setting="$(cat /tmp/whiptail)"
		if ! [ "$new_setting" = "C" ]; then
			if [ "$new_setting" = "0" ]; then
				new_setting= # Empty disables automatic boot
				current_msg="$CONFIG_BRAND_NAME will not boot automatically."
			elif [ "$new_setting" = "1" ]; then
				current_msg="$CONFIG_BRAND_NAME will boot automatically after 1 second."
			else
				current_msg="$CONFIG_BRAND_NAME will boot automatically after $new_setting seconds."
			fi
			set_user_config "CONFIG_AUTO_BOOT_TIMEOUT" "$new_setting"
			whiptail_type $BG_COLOR_MAIN_MENU --title 'Config change successful' \
				--msgbox "$current_msg\nSave the config change and reboot for it to go into effect." 0 80
		fi
		;;
	"A")
		if [ "$CONFIG_BASIC_NO_AUTOMATIC_DEFAULT" != "y" ]; then
			if (whiptail --title 'Disable automatic default boot?' \
				--yesno "You will need to select a default boot option.
                    \nIf the boot options are changed, such as for an OS update,
                    \nyou will be prompted to select a new default.
                    \n\nDo you want to proceed?" 0 80); then

				set_user_config "CONFIG_BASIC_NO_AUTOMATIC_DEFAULT" "y"

				whiptail_type $BG_COLOR_MAIN_MENU --title 'Config change successful' \
					--msgbox "Automatic default boot disabled;\nsave the config change and reboot for it to go into effect." 0 80
			fi
		else
			if (whiptail --title 'Enable automatic default boot?' \
				--yesno "The first boot option will be used automatically.
                    \n\nDo you want to proceed?" 0 80); then

				set_user_config "CONFIG_BASIC_NO_AUTOMATIC_DEFAULT" "n"

				whiptail_type $BG_COLOR_MAIN_MENU --title 'Config change successful' \
					--msgbox "Automatic default boot enabled;\nsave the config change and reboot for it to go into effect." 0 80
			fi
		fi
		;;
	"U")
		if [ "$CONFIG_BASIC_USB_AUTOBOOT" != "y" ]; then
			if (whiptail --title 'Enable USB automatic boot?' \
				--yesno "During boot, an attached bootable USB disk will be booted
                    \nby default instead of the installed operating system.
                    \n\nDo you want to proceed?" 0 80); then

				set_user_config "CONFIG_BASIC_USB_AUTOBOOT" "y"

				whiptail_type $BG_COLOR_MAIN_MENU --title 'Config change successful' \
					--msgbox "USB automatic boot enabled;\nsave the config change and reboot for it to go into effect." 0 80
			fi
		else
			if (whiptail --title 'Disable USB automatic boot?' \
				--yesno "USB disks will no longer be booted by default.
                    \n\nDo you want to proceed?" 0 80); then

				set_user_config "CONFIG_BASIC_USB_AUTOBOOT" "n"

				whiptail_type $BG_COLOR_MAIN_MENU --title 'Config change successful' \
					--msgbox "USB automatic boot disabled;\nsave the config change and reboot for it to go into effect." 0 80
			fi
		fi
		;;
	"N")
		if [ "$CONFIG_AUTOMATIC_POWERON" != "y" ]; then
			if (whiptail --title 'Enable automatic power-on?' \
				--yesno "The system will boot automatically when power is applied.
                    \n\nDo you want to proceed?" 0 80); then

				set_user_config "CONFIG_AUTOMATIC_POWERON" "y"

				whiptail_type $BG_COLOR_MAIN_MENU --title 'Config change successful' \
					--msgbox "Automatic power-on enabled;\nsave the config change and reboot for it to go into effect." 0 80
			fi
		else
			if (whiptail --title 'Disable automatic power-on?' \
				--yesno "The system will stay off when power is applied.
                    \n\nDo you want to proceed?" 0 80); then

				set_user_config "CONFIG_AUTOMATIC_POWERON" "n"

				# Disable the EC BRAM setting too, otherwise it persists until
				# manually disabled.  On the off chance the user does not actually
				# flash this change, we'll enable it again during boot.
				set_ec_poweron.sh n

				whiptail_type $BG_COLOR_MAIN_MENU --title 'Config change successful' \
					--msgbox "Automatic power-on disabled;\nsave the config change and reboot for it to go into effect." 0 80
			fi
		fi
		;;
	"S")
		if [ "$CONFIG_BOOT_USB_STORAGE" != "y" ]; then
			if (whiptail_warning --title 'Enable USB storage for /boot?' \
				--yesno "USB storage will be included in normal /boot discovery.\n\nHeads will read attached USB storage before verifying boot files.\nThis does not select the separate USB installer boot path.\n\nUnlock hardware-encrypted drives before boot or device selection.\nChanging this setting may require resealing the TPM secrets\nafter saving the configuration and rebooting.\n\nDo you want to proceed?" 0 80); then
				set_user_config "CONFIG_BOOT_USB_STORAGE" "y"
				whiptail_type $BG_COLOR_MAIN_MENU --title 'Config change successful' \
					--msgbox "USB storage for /boot enabled.\nUse 'Change the /boot device' to select an unlocked USB partition.\n\nSave the current configuration to keep this setting after reboot." 0 80
			fi
		else
			if (whiptail --title 'Disable USB storage for /boot?' \
				--yesno "Normal /boot discovery will no longer enable USB storage.\n\nUSB drivers already loaded remain active until reboot. Other USB\nfeatures can still enable them when needed.\n\nDo you want to proceed?" 0 80); then
				set_user_config "CONFIG_BOOT_USB_STORAGE" "n"
				whiptail_type $BG_COLOR_MAIN_MENU --title 'Config change successful' \
					--msgbox "USB storage for /boot disabled.\nSave the current configuration and reboot for this change to take\nfull effect. You may need to reseal the TPM secrets afterwards." 0 80
			fi
		fi
		;;
	"p")
		if [[ ${CONFIG_BOOT_USB_REMOVE_PAUSE:-n} == y ]]; then
			set_user_config CONFIG_BOOT_USB_REMOVE_PAUSE n
		elif whiptail --title 'Pause before starting Xen?' \
			--yesno "After loading Xen, the kernel and initramfs, unmount USB /boot and wait for Enter so you can remove the drive.\n\nEnable this only if the running OS can start without the USB drive." 0 75; then
			set_user_config CONFIG_BOOT_USB_REMOVE_PAUSE y
		fi
		;;
	"K")
		if [ "$CONFIG_USER_USB_KEYBOARD" != "y" ]; then
			if (whiptail --title 'Enable USB Keyboard?' \
				--yesno "USB keyboards will be usable in $CONFIG_BRAND_NAME.
                    \n\nEnabling USB keyboards could allow a compromised USB device to control
                    \n$CONFIG_BRAND_NAME.
                    \n\nDo you want to proceed?" 0 80); then

				set_user_config "CONFIG_USER_USB_KEYBOARD" "y"

				whiptail_type $BG_COLOR_MAIN_MENU --title 'Config change successful' \
					--msgbox "USB Keyboard support has been enabled;\nsave the config change and reboot for it to go into effect." 0 80

			fi
		else
			if (whiptail --title 'Disable USB Keyboard?' \
				--yesno "Only the built-in keyboard will be usable in $CONFIG_BRAND_NAME.
                    \n\nDo you want to proceed?" 0 80); then

				set_user_config "CONFIG_USER_USB_KEYBOARD" "n"

				whiptail_type $BG_COLOR_MAIN_MENU --title 'Config change successful' \
					--msgbox "USB Keyboard support has been disabled;\nsave the config change and reboot for it to go into effect." 0 80
			fi
		fi
		;;
	"k")
		KEYMAP_ROOT="/usr/lib/kbd/keymaps"
		CURRENT_KEYMAP="$(load_config_value CONFIG_KEYBOARD_KEYMAP)"

		while true; do
			# Guide user into finding which keyboard type he has
			whiptail_type $BG_COLOR_MAIN_MENU --title "Keyboard Layout Type" \
				--menu "Look at the first row of your keyboard and select the layout type:" 0 60 3 \
				"qwerty" "QWERTY (most common: US, UK, etc.)" \
				"qwertz" "QWERTZ (German, Central Europe)" \
				"azerty" "AZERTY (French, Belgian)" \
				"Cancel" "Cancel keymap selection" \
				2>/tmp/whiptail || break

			layout_choice=$(cat /tmp/whiptail)
			case "$layout_choice" in
			"Cancel" | "")
				break
				;;
			"qwerty" | "qwertz" | "azerty")
				BROWSE_DIR="$KEYMAP_ROOT/i386/$layout_choice"
				;;
			*)
				whiptail_error --title "Invalid selection" --msgbox "Invalid layout selection." 0 40
				break
				;;
			esac

			while true; do
				menu_entries=()
				# Add ".." at the top to go back to layout selection
				menu_entries+=(".." "Back to layout selection")
				# List .map files in the selected layout directory
				for entry in "$BROWSE_DIR"/*.map; do
					[ -f "$entry" ] && menu_entries+=("$(basename "$entry")" "$(basename "$entry")")
				done
				menu_entries+=("Cancel" "Cancel")

				if [ ${#menu_entries[@]} -le 2 ]; then
					whiptail_error --title "No keymaps" --msgbox "No keymaps found in $BROWSE_DIR." 0 60
					break
				fi

				whiptail_type $BG_COLOR_MAIN_MENU --title "Select Keymap" \
					--menu "Select a keymap file for $layout_choice layout.\n\n(Current: ${CURRENT_KEYMAP:-none})" 0 80 18 \
					"${menu_entries[@]}" 2>/tmp/whiptail || break

				choice=$(cat /tmp/whiptail)
				if [ "$choice" = "Cancel" ]; then
					break 2
				fi
				if [ "$choice" = ".." ]; then
					# Go back to layout selection
					break
				elif [[ "$choice" == *.map ]]; then
					SELECTED_KEYMAP="$BROWSE_DIR/$choice"
					load_keymap "$SELECTED_KEYMAP"
					STATUS_OK "Keymap loaded: $SELECTED_KEYMAP"
					INFO "You can now test your keyboard layout in this shell."
					INPUT "Test your keymap now. Press Enter to continue:" dummy
					if whiptail --title "Keep this keymap?" \
						--yesno "Do you want to use this keymap?\n\n$SELECTED_KEYMAP" 0 70; then
						set_user_config "CONFIG_KEYBOARD_KEYMAP" "$SELECTED_KEYMAP"
						whiptail_type $BG_COLOR_MAIN_MENU --title "Keymap set" --msgbox "Keymap set to:\n\n$SELECTED_KEYMAP\n\nSave the config change and reboot for it to go into effect." 0 70
						break 2
					fi
					load_keymap "$CURRENT_KEYMAP"
				fi
			done
		done
		;;
	"Z")
		unset output_choice
		whiptail_type $BG_COLOR_MAIN_MENU --title "Informational / Debug Output" \
			--menu "$CONFIG_BRAND_NAME can display informational or debug output.\n\nChoose the output level:" 0 80 10 \
			0 'None - Show no extra output' \
			1 "Info - Show information about operations in $CONFIG_BRAND_NAME" \
			2 "Debug - Show detailed information suitable for debugging $CONFIG_BRAND_NAME" \
			2>/tmp/whiptail || recovery "GUI menu failed"

		output_choice=$(cat /tmp/whiptail)
		# The debug toggle (None/Info/Debug) must control what kernel
		# parameters reach the kexec'd OS.  Three keywords are managed:
		#   debug  --  verbose console output (KERN_DEBUG)
		#   quiet  --  suppress most kernel messages
		#   splash --  show a graphical bootsplash
		#
		# In Debug mode:   kernel gets "debug", strips "quiet splash"
		# In Info/None:    kernel gets "quiet splash", strips "debug"
		#
		# Toggling between levels must be idempotent: strip all three
		# keywords from both the ADD and REMOVE lists first, then re-add
		# only the ones appropriate for the chosen level.  This guarantees
		# no duplicate params regardless of how many times the user toggles.
		_kernel_add_raw=$(load_config_value CONFIG_BOOT_KERNEL_ADD)
		_kernel_remove_raw=$(load_config_value CONFIG_BOOT_KERNEL_REMOVE)
		DEBUG "config-gui: debug toggle: raw kernel ADD='$_kernel_add_raw'"
		DEBUG "config-gui: debug toggle: raw kernel REMOVE='$_kernel_remove_raw'"
		_kernel_add_clean="${_kernel_add_raw:-}"
		_kernel_remove_clean="${_kernel_remove_raw:-}"
		for _keyword in debug quiet splash; do
			_kernel_add_clean=" $_kernel_add_clean "
			_kernel_add_clean="${_kernel_add_clean// $_keyword / }"
			_kernel_remove_clean=" $_kernel_remove_clean "
			_kernel_remove_clean="${_kernel_remove_clean// $_keyword / }"
		done
		_kernel_add_clean=$(echo "${_kernel_add_clean# }" | xargs)
		_kernel_remove_clean=$(echo "${_kernel_remove_clean# }" | xargs)
		DEBUG "config-gui: debug toggle: clean ADD='$_kernel_add_clean'"
		DEBUG "config-gui: debug toggle: clean REMOVE='$_kernel_remove_clean'"

		case "$output_choice" in
		0)
			DEBUG "config-gui: debug toggle: applying level=0 (None/quiet)"
			set_user_config "CONFIG_DEBUG_OUTPUT" "n"
			set_user_config "CONFIG_ENABLE_FUNCTION_TRACING_OUTPUT" "n"
			set_user_config "CONFIG_QUIET_MODE" "y"
			# Quiet mode: kernel gets quiet+splash, debug is stripped
			_kernel_add_final="${_kernel_add_clean:+$_kernel_add_clean }quiet splash"
			_kernel_remove_final="${_kernel_remove_clean:+$_kernel_remove_clean }debug"
			DEBUG "config-gui: debug toggle: final ADD='$_kernel_add_final'"
			DEBUG "config-gui: debug toggle: final REMOVE='$_kernel_remove_final'"
			set_user_config "CONFIG_BOOT_KERNEL_ADD" "$_kernel_add_final"
			set_user_config "CONFIG_BOOT_KERNEL_REMOVE" "$_kernel_remove_final"
			;;
		1)
			DEBUG "config-gui: debug toggle: applying level=1 (Info)"
			set_user_config "CONFIG_DEBUG_OUTPUT" "n"
			set_user_config "CONFIG_ENABLE_FUNCTION_TRACING_OUTPUT" "n"
			set_user_config "CONFIG_QUIET_MODE" "n"
			# Info mode: kernel gets quiet+splash, debug is stripped
			_kernel_add_final="${_kernel_add_clean:+$_kernel_add_clean }quiet splash"
			_kernel_remove_final="${_kernel_remove_clean:+$_kernel_remove_clean }debug"
			DEBUG "config-gui: debug toggle: final ADD='$_kernel_add_final'"
			DEBUG "config-gui: debug toggle: final REMOVE='$_kernel_remove_final'"
			set_user_config "CONFIG_BOOT_KERNEL_ADD" "$_kernel_add_final"
			set_user_config "CONFIG_BOOT_KERNEL_REMOVE" "$_kernel_remove_final"
			;;
		2)
			DEBUG "config-gui: debug toggle: applying level=2 (Debug)"
			set_user_config "CONFIG_DEBUG_OUTPUT" "y"
			set_user_config "CONFIG_ENABLE_FUNCTION_TRACING_OUTPUT" "y"
			set_user_config "CONFIG_QUIET_MODE" "n"
			# Debug mode: kernel gets debug, quiet+splash are stripped
			_kernel_add_final="${_kernel_add_clean:+$_kernel_add_clean }debug"
			_kernel_remove_final="${_kernel_remove_clean:+$_kernel_remove_clean }quiet splash"
			DEBUG "config-gui: debug toggle: final ADD='$_kernel_add_final'"
			DEBUG "config-gui: debug toggle: final REMOVE='$_kernel_remove_final'"
			set_user_config "CONFIG_BOOT_KERNEL_ADD" "$_kernel_add_final"
			set_user_config "CONFIG_BOOT_KERNEL_REMOVE" "$_kernel_remove_final"
			;;
		esac
		whiptail_type $BG_COLOR_MAIN_MENU --title 'Config change successful' \
			--msgbox "Output level changed.\nSave the config change and reboot for it to go into effect." 0 80
		;;
	esac
done
exit 0
