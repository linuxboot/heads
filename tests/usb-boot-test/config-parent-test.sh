#!/bin/bash
# Exercise config-gui as a child of the normal and Basic GUIs.
set -e -o pipefail

REPO=${HEADS_SOURCE_ROOT:-$(cd "$(dirname "$0")/../.." && pwd)}
# Fixture paths are embedded in generated shell scripts. Use a shell-safe prefix.
WORK=$(mktemp -d "/tmp/heads-config-parent-test.XXXXXXXX")
trap 'rm -rf -- "$WORK"' EXIT
export WORK
export TEST_FS="$WORK/root"
export TEST_EVENTS="$WORK/events"
mkdir -p "$TEST_FS"/{etc,tmp,boot,dev,proc,sys,lib/modules,bin} "$WORK/bin"
touch "$TEST_FS/lib/modules/usb-storage.ko"

fixture_copy() {
	sed -E "s#/(etc|tmp|boot|dev|proc|sys|lib|bin|\.gnupg)/#$TEST_FS/\1/#g; s#/boot([\" \t;]|$)#$TEST_FS/boot\1#g" "$1" > "$2"
}
fixture_copy "$REPO/initrd/etc/functions.sh" "$TEST_FS/etc/functions.sh"
fixture_copy "$REPO/initrd/bin/gui-init.sh" "$WORK/gui-init.sh"
fixture_copy "$REPO/initrd/bin/gui-init-basic.sh" "$WORK/gui-init-basic.sh"
fixture_copy "$REPO/initrd/bin/config-gui.sh" "$WORK/config-gui.sh"

cat > "$WORK/stubs.sh" <<'STUBS'
# Script user input only. Device selection, config writes and their handoff to
# the parent are handled by the actual child and parent scripts.
read -r -a menu_choices <<< "${TEST_MENU_CHOICES:-S x}"
read -r -a device_choices <<< "${TEST_DEVICE_CHOICES:-target}"
TRACE_FUNC() { :; }
DEBUG() { :; }
detect_heads_tty() { :; }
whiptail() { return "${TEST_CANCEL:-0}"; }
whiptail_warning() { whiptail "$@"; }
whiptail_error() {
	if [[ " $* " == *' --menu '* ]]; then
		printf 'boot error menu\n' >> "$TEST_EVENTS"
		# A second visit is unexpected. Exit to the main menu so a
		# regression fails the trace assertion instead of hanging.
		printf '%s\n' "${boot_error_choice:-b}" >&2
		boot_error_choice=m
	fi
}
whiptail_type() {
	case " $* " in
	*' --menu '*)
		case " $* " in
		*'Config Management Menu'*)
			local choice="${menu_choices[0]:?fixture ran out of menu choices}"
			while [[ $# -gt 0 && $1 != --menu ]]; do shift; done
			shift 5 # --menu, prompt, height, width, menu height
			while (( $# >= 2 )); do
				if [[ $1 == "$choice" ]]; then
					printf '%s\n' "$choice" >&2
					menu_choices=("${menu_choices[@]:1}")
					return 0
				fi
				shift 2 # tag and description
			done
			printf 'Unavailable configuration menu choice: %s\n' "$choice" >> "$TEST_EVENTS"
			exit 1
			;;
		*) printf 'c\n' >&2;;
		esac
		;;
	esac
}
fdisk() { printf 'Disk %s: 1 GB\n' "$TEST_FS"/dev/*; }
file_selector() {
	FILE="$TEST_FS/dev/${device_choices[0]:?fixture ran out of device choices}"
	device_choices=("${device_choices[@]:1}")
	grep -Fxq -- "$FILE" "$1"
}
mount() {
	printf 'mount %s\n' "${3##*/}" >> "$TEST_EVENTS"
	[[ "$3" != "$TEST_FS/dev/failed" && -e "$3" ]] || return 1
	printf '%s %s tmpfs ro 0 0\n' "$3" "$4" > "$TEST_FS/proc/mounts"
}
umount() {
	printf 'umount\n' >> "$TEST_EVENTS"
	: > "$TEST_FS/proc/mounts"
}
get_config_display_action() { printf Enable; }
get_inverted_config_display_action() { printf Disable; }
enable_usb() { printf 'usb\n' >> "$TEST_EVENTS"; }
enable_usb_storage() { printf 'storage\n' >> "$TEST_EVENTS"; }
STUBS
printf '\n. "%s/stubs.sh"\n' "$WORK" >> "$TEST_FS/etc/functions.sh"
for file in gui_functions.sh gpg_functions.sh luks-functions.sh; do
	: > "$TEST_FS/etc/$file"
done

# Run the actual configuration script in a separate process. The wrapper can
# then report failure to test a child which changed settings before failing.
cat > "$WORK/bin/config-gui.sh" <<'CHILD'
#!/bin/bash
bash "$WORK/config-gui.sh" "$@" || exit $?
exit "${TEST_CHILD_STATUS:-0}"
CHILD
chmod +x "$WORK/bin/config-gui.sh"
export PATH="$WORK/bin:$PATH"

run_case() {
	local initial="$1" expected="$2" child_status="$3" cancel="$4"
	printf 'export CONFIG_BOOT_USB_STORAGE="%s"\nexport TEST_UNRELATED="retained"\n' "$initial" > "$TEST_FS/etc/config"
	: > "$TEST_FS/etc/config.user"
	cp "$TEST_FS/etc/config" "$TEST_FS/tmp/config"
	: > "$TEST_EVENTS"
	: > "$TEST_FS/proc/mounts"
	export _HEADS_TEST=y TEST_MENU_CHOICES="S x" TEST_CHILD_STATUS="$child_status" TEST_CANCEL="$cancel"
	# The upstream test guard loads all GUI functions without entering boot.
	. "$WORK/$gui"
	local status=0
	show_options_menu || status=$?
	[[ "$status" == "$child_status" ]]
	[[ "$CONFIG_BOOT_USB_STORAGE" == "$expected" ]]
	[[ "$TEST_UNRELATED" == retained ]]
	[[ $(load_config_value CONFIG_BOOT_USB_STORAGE) == "$expected" ]]
	# The same parent now uses the updated setting in subsequent discovery.
	enable_boot_usb_storage
	if [[ "$expected" == y ]]; then
		diff -u <(printf 'usb\nstorage\n') "$TEST_EVENTS"
	else
		[[ ! -s "$TEST_EVENTS" ]]
	fi
}

check_boot_selection() {
	local saved="$1" menus="$2" expected="$3" devices="${4:-target}" expected_status="${5:-0}"
	local quote="${6:-\"}" status=0
	printf 'export CONFIG_BOOT_DEV=%s%s/dev/%s%s\nexport CONFIG_BOOT_USB_STORAGE="n"\n' \
		"$quote" "$TEST_FS" "$saved" "$quote" > "$TEST_FS/etc/config"
	: > "$TEST_FS/etc/config.user"
	cp "$TEST_FS/etc/config" "$TEST_FS/tmp/config"
	touch "$TEST_FS/dev/"{saved,target,detected,failed}
	: > "$TEST_EVENTS"
	: > "$TEST_FS/proc/mounts"
	export _HEADS_TEST=y TEST_MENU_CHOICES="$menus" TEST_DEVICE_CHOICES="$devices" TEST_CHILD_STATUS=0
	. "$WORK/$gui"
	CONFIG_BOOT_DEV="$TEST_FS/dev/detected"
	show_options_menu || status=$?
	[[ "$status" == "$expected_status" ]]
	if [[ "$menus" == x ]]; then
		[[ ! -s "$TEST_EVENTS" && ! -s "$TEST_FS/proc/mounts" ]]
		cmp "$TEST_FS/etc/config" "$TEST_FS/tmp/config"
	fi
	case "$devices" in
	'target failed')
		diff -u <(printf 'usb\nstorage\nmount target\nusb\nstorage\numount\nmount failed\n') "$TEST_EVENTS"
		[[ ! -s "$TEST_FS/proc/mounts" ]]
		[[ $CONFIG_BOOT_USB_STORAGE == y ]]
		;;
	failed)
		diff -u <(printf 'mount failed\n') "$TEST_EVENTS"
		[[ ! -s "$TEST_FS/proc/mounts" ]]
		;;
	esac
	if [[ "$CONFIG_BOOT_DEV" != "$TEST_FS/dev/$expected" ]]; then
		printf 'Expected active device %s, got %s\n' "$expected" "$CONFIG_BOOT_DEV" >&2
		return 1
	fi
	: > "$TEST_FS/proc/mounts"
	mount_boot
	grep -Fqx "$TEST_FS/dev/$expected $TEST_FS/boot tmpfs ro 0 0" "$TEST_FS/proc/mounts"
}
test_discovered_boot_survives_menu() { check_boot_selection saved x detected; }
test_selected_boot_replaces_discovered() { check_boot_selection saved 'b x' target; }
test_reselected_saved_boot_becomes_active() { check_boot_selection target 'b x' target; }
test_reselection_survives_later_mount_failure() { check_boot_selection target 'S b b' target 'target failed' 1; }
test_failed_first_selection_keeps_discovered() { check_boot_selection saved b detected failed 1; }
test_quoted_saved_boot_survives_unchanged_menu() { check_boot_selection saved x detected target 0 "'"; }

test_boot_error_menu_keeps_last_successful_selection() {
	printf 'export CONFIG_BOOT_DEV="%s/dev/target"\nexport CONFIG_BOOT_USB_STORAGE="n"\n' "$TEST_FS" > "$TEST_FS/etc/config"
	: > "$TEST_FS/etc/config.user"
	cp "$TEST_FS/etc/config" "$TEST_FS/tmp/config"
	touch "$TEST_FS/dev/"{target,failed}
	: > "$TEST_EVENTS"
	: > "$TEST_FS/proc/mounts"
	export _HEADS_TEST=y TEST_MENU_CHOICES=b TEST_DEVICE_CHOICES='target failed' TEST_CHILD_STATUS=0
	. "$WORK/$gui"
	CONFIG_BOOT_DEV="$TEST_FS/dev/missing"
	mount_boot
	diff -u <(printf 'boot error menu\nmount target\numount\nmount failed\nmount target\n') "$TEST_EVENTS"
	[[ "$CONFIG_BOOT_DEV" == "$TEST_FS/dev/target" ]]
	grep -Fqx "$TEST_FS/dev/target $TEST_FS/boot tmpfs ro 0 0" "$TEST_FS/proc/mounts"
}

test_enable() { run_case n y 0 0; }
test_disable() { run_case y n 0 0; }
test_child_failure_after_change() { run_case y n 23 0; }
test_child_failure_without_change() { run_case y y 23 1; }

test_usb_removal_pause_menu() {
	printf 'export CONFIG_BOOT_USB_STORAGE="y"\n' > "$TEST_FS/etc/config"
	: > "$TEST_FS/etc/config.user"
	cp "$TEST_FS/etc/config" "$TEST_FS/tmp/config"
	export _HEADS_TEST=y TEST_MENU_CHOICES="p x" TEST_CHILD_STATUS=0 TEST_CANCEL=1
	. "$WORK/$gui"
	show_options_menu
	[[ ${CONFIG_BOOT_USB_REMOVE_PAUSE:-n} == n ]]
	export TEST_CANCEL=0
	show_options_menu
	[[ $CONFIG_BOOT_USB_REMOVE_PAUSE == y ]]
	show_options_menu
	[[ $CONFIG_BOOT_USB_REMOVE_PAUSE == n && $CONFIG_BOOT_USB_STORAGE == y ]]
}

PASS=0
FAIL=0
for test in test_enable test_disable test_child_failure_after_change test_child_failure_without_change \
	test_discovered_boot_survives_menu test_selected_boot_replaces_discovered test_reselected_saved_boot_becomes_active \
	test_reselection_survives_later_mount_failure test_failed_first_selection_keeps_discovered \
	test_quoted_saved_boot_survives_unchanged_menu test_boot_error_menu_keeps_last_successful_selection test_usb_removal_pause_menu; do
	export -f "$test" run_case check_boot_selection
	for gui in gui-init.sh gui-init-basic.sh; do
		case $gui in
			gui-init.sh) CONFIG_BASIC=n ;;
			gui-init-basic.sh) CONFIG_BASIC=y ;;
		esac
		export gui CONFIG_BASIC
		if bash -e -o pipefail -c "$test" > "$WORK/result" 2>&1; then
			printf 'PASS %s %s\n' "$gui" "$test"
			PASS=$((PASS + 1))
		else
			printf 'FAIL %s %s\n' "$gui" "$test"
			cat "$WORK/result"
			FAIL=$((FAIL + 1))
		fi
	done
done

# Exercise the real reset menu and disk discovery. Record destructive commands
# and emulate only the device probe, mounts and firmware operations.
cat >> "$TEST_FS/etc/gui_functions.sh" <<'STUBS'
enable_usb_storage() { printf 'storage failed\n' >> "$TEST_EVENTS"; return 1; }
# Discovery starts with no mount and must tolerate the failed initial unmount.
umount() { printf 'umount\n' >> "$TEST_EVENTS"; return 1; }
fdisk() { printf 'Disk %s/dev/internal: 1 GB\n' "$TEST_FS"; }
device_has_partitions() { return 1; }
mount_possible_boot_device() {
	[[ $1 == "$TEST_FS/dev/internal" && -e $1 ]] || return 1
	printf 'mounted internal\n' >> "$TEST_EVENTS"
}
mount() {
	[[ $1 == -o && $3 == "$TEST_FS/boot" ]] || return 1
	printf '%s\n' "$2" >> "$TEST_EVENTS"
	[[ $2 != remount,rw || $TEST_RESET_CASE != readonly ]]
}
rm() {
	case "$2" in
	"$TEST_FS/.gnupg/session-key") printf 'clear key\n' >> "$TEST_EVENTS" ;;
	"$TEST_FS/boot/kexec.sig") printf 'clear signature\n' >> "$TEST_EVENTS" ;;
	*) printf 'Unexpected reset deletion: %s\n' "$*" >&2; exit 99 ;;
	esac
}
cbfs.sh() {
	case $3 in
	-l) printf 'heads/user\n' ;;
	-d) printf 'clear ROM entry %s\n' "$4" >> "$TEST_EVENTS" ;;
	*) return 1 ;;
	esac
}
STUBS
cat > "$TEST_FS/bin/flash.sh" <<'STUB'
#!/bin/sh
case "$1" in
-r) printf 'fixture ROM\n' > "$2" ;;
-c) printf 'flash\n' >> "$TEST_EVENTS" ;;
*) exit 1 ;;
esac
STUB
for operation in tpm-reset reboot; do
	printf '#!/bin/sh\necho %s >> "$TEST_EVENTS"\n' "$operation" > "$TEST_FS/bin/$operation.sh"
done
chmod +x "$TEST_FS/bin/"*.sh
mkdir -p "$TEST_FS/.gnupg"
touch "$TEST_FS/.gnupg/session-key" "$TEST_FS/boot/kexec.sig"
for TEST_RESET_CASE in missing readonly internal; do
	export TEST_RESET_CASE TEST_MENU_CHOICES=x TEST_CANCEL=0
	: > "$TEST_FS/proc/mounts"
	: > "$TEST_EVENTS"
	usb=y
	if [[ $TEST_RESET_CASE != missing ]]; then touch "$TEST_FS/dev/internal"; fi
	if [[ $TEST_RESET_CASE == readonly ]]; then usb=n; fi
	printf 'export CONFIG_BOOT_DEV="%s/dev/disconnected"\nexport CONFIG_BOOT_USB_STORAGE=%s\nexport CONFIG_TPM=y\n' \
		"$TEST_FS" "$usb" > "$TEST_FS/tmp/config"
	status=0
	bash "$WORK/config-gui.sh" r || status=$?
	case $TEST_RESET_CASE in
	missing) expected_status=1; expected=$'usb\nstorage failed\numount' ;;
	readonly) expected_status=1; expected=$'umount\nmounted internal\nremount,rw' ;;
	internal)
		expected_status=0
		expected=$'usb\nstorage failed\numount\nmounted internal\nremount,rw\nclear signature\nremount,ro\nclear key\nclear ROM entry heads/user\nflash\ntpm-reset\nreboot'
		;;
	esac
	if [[ $status == "$expected_status" ]] && diff -u <(printf '%s\n' "$expected") "$TEST_EVENTS"; then
		printf 'PASS reset %s\n' "$TEST_RESET_CASE"
		PASS=$((PASS + 1))
	else
		printf 'FAIL reset %s (status %s, expected %s)\n' "$TEST_RESET_CASE" "$status" "$expected_status"
		cat "$TEST_EVENTS"
		FAIL=$((FAIL + 1))
	fi
done
printf '\n%d passed; %d failed\n' "$PASS" "$FAIL"
[[ "$FAIL" == 0 ]]
