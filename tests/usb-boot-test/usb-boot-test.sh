#!/bin/bash
# Host-only regression tests: no real devices, mounts, TPM or firmware access.
set -e -o pipefail

REPO=${HEADS_SOURCE_ROOT:-$(cd "$(dirname "$0")/../.." && pwd)}
WORK=$(mktemp -d "${TMPDIR:-/tmp}/heads-usb-boot-test.XXXXXXXX")
trap 'rm -rf -- "$WORK"' EXIT
export WORK
export TEST_FS="$WORK/root"
export TEST_EVENTS="$WORK/events"
mkdir -p "$TEST_FS"/{etc,tmp,boot,dev,proc,sys/class/tpm/tpm0,lib/modules,bin}

# Production scripts use initramfs paths. Redirect only those paths to this
# test's private directory; keep the production control flow unchanged.
fixture_copy() {
	sed -E "s#/(etc|tmp|boot|dev|proc|sys|lib|bin)/#$TEST_FS/\1/#g; s#/boot([\" \t;]|$)#$TEST_FS/boot\1#g" "$1" > "$2"
}
fixture_copy "$REPO/initrd/etc/functions.sh" "$TEST_FS/etc/functions.sh"
fixture_copy "$REPO/initrd/bin/config-gui.sh" "$WORK/config-gui.sh"
fixture_copy "$REPO/initrd/sbin/insmod.sh" "$WORK/insmod.sh"

# generic-init and kexec-seal-key have no source guard. Extract only the named
# function / complete policy branch, with checked unique anchors. Do not run
# their interactive boot or destructive key-management main bodies on the host.
[[ $(grep -c '^mount_boot()' "$REPO/initrd/bin/generic-init.sh") == 1 ]]
awk '/^mount_boot\(\)/ {copy=1} copy {print} copy && /^}/ {exit}' \
	"$REPO/initrd/bin/generic-init.sh" > "$WORK/generic-function.orig"
fixture_copy "$WORK/generic-function.orig" "$WORK/generic-function.sh"
[[ $(grep -c '^if .*CONFIG_USER_USB_KEYBOARD' "$REPO/initrd/bin/kexec-seal-key.sh") == 1 ]]
awk '/^if .*CONFIG_USER_USB_KEYBOARD/ {copy=1} copy {print} copy && /^fi$/ {exit}' \
	"$REPO/initrd/bin/kexec-seal-key.sh" > "$WORK/pcr5.orig"
fixture_copy "$WORK/pcr5.orig" "$WORK/pcr5.sh"
bash -n "$WORK/generic-function.sh"
bash -n "$WORK/pcr5.sh"

cat > "$WORK/stubs.sh" <<'STUBS'
event() { printf '%s\n' "$*" >> "$TEST_EVENTS"; }
TRACE_FUNC() { :; }
DEBUG() { :; }
STATUS() { :; }
STATUS_OK() { :; }
INFO() { :; }
LOG() { :; }
WARN() { event warning; }
DIE() { event fatal; exit 71; }
recovery() { event recovery; return 1; }
mount() { event mount; return "${TEST_MOUNT_STATUS:-0}"; }
umount() { event umount; }
fdisk() { event scan; [[ ${TEST_DISK_PRESENT:-n} != y ]] || printf 'Disk %s/dev/target: 1 GB\n' "$TEST_FS"; }
device_has_partitions() { return 1; }
mount_possible_boot_device() { event probe; return "${TEST_PROBE_STATUS:-0}"; }
whiptail() { return "${TEST_ANSWER:-0}"; }
whiptail_warning() { whiptail "$@"; }
whiptail_error() { event dialog-error; return 0; }
whiptail_type() {
	case " $* " in *' --menu '*) printf 'x\n' >&2;; *) :;; esac
}
file_selector() { event select; FILE="$TEST_FS/dev/target"; }
if [[ ${TEST_REAL_CONFIG:-n} != y ]]; then
	set_user_config() { event "set $1 $2"; }
	set_config() { event "set $2 $3"; }
	combine_configs() { :; }
fi
get_config_display_action() { printf Enable; }
get_inverted_config_display_action() { printf Disable; }
tpmr.sh() { event "tpm $*"; }
lsmod() { cat "$WORK/loaded"; }
sleep() { event sleep; }
list_usb_storage() { printf '%s/dev/target\n' "$TEST_FS"; }
busybox() {
	[[ $1 == insmod ]] || return 99
	local name=${2##*/}
	name=${name%.ko}
	event "load $name"
	printf '%s 0 0\n' "${name//-/_}" >> "$WORK/loaded"
}
insmod.sh() { bash "$WORK/insmod.sh" "$@"; }
if [[ ${TEST_REAL_MODULES:-n} != y ]]; then
	enable_usb() {
		event usb
		[[ ${TEST_USB_FAIL:-n} != y ]] || DIE 'simulated controller failure'
	}
	enable_usb_storage() {
		event storage
		[[ ${TEST_STORAGE_FAIL:-n} != y ]] || DIE 'simulated storage failure'
		[[ ${TEST_CREATE_TARGET:-n} != y ]] || : > "$TEST_FS/dev/target"
	}
fi
STUBS
# Source the actual function definitions, then replace only dependencies with
# side-effect-free recording stubs. The new helper and detector stay real.
printf '\n. "%s/stubs.sh"\n' "$WORK" >> "$TEST_FS/etc/functions.sh"
printf '. "%s/stubs.sh"\n' "$WORK" > "$TEST_FS/etc/gui_functions.sh"

reset_fixture() {
	: > "$TEST_EVENTS"
	: > "$WORK/loaded"
	: > "$TEST_FS/proc/mounts"
	rm -f -- "$TEST_FS/dev/target" "$TEST_FS/dev/tpmrm0" \
		"$TEST_FS/sys/class/tpm/tpm0/pcrs" "$TEST_FS/bin/tpm" "$TEST_FS/bin/tpm2"
	: > "$TEST_FS/etc/config.user"
	unset CONFIG_BOOT_USB_STORAGE CONFIG_USER_USB_KEYBOARD CONFIG_USB_KEYBOARD_REQUIRED _USB_ENABLED
	export CONFIG_BOOT_DEV="$TEST_FS/dev/target"
	export TEST_REAL_CONFIG=n TEST_REAL_MODULES=n TEST_USB_FAIL=n TEST_STORAGE_FAIL=n TEST_CREATE_TARGET=n
	export TEST_DISK_PRESENT=n TEST_PROBE_STATUS=0 TEST_MOUNT_STATUS=0 TEST_ANSWER=0
	printf 'CONFIG_BASIC=n\nCONFIG_BOOT_DEV="%s/dev/target"\n' "$TEST_FS" > "$TEST_FS/etc/config"
	cp "$TEST_FS/etc/config" "$TEST_FS/tmp/config"
}
events_are() { diff -u <(printf '%s' "$1") "$TEST_EVENTS"; }
no_secret_operations() { ! grep -Eq '^(recovery|tpm|load|fatal)( |$)' "$TEST_EVENTS"; }
load_functions() { . "$TEST_FS/etc/functions.sh"; }

test_defaults() {
	load_functions
	enable_boot_usb_storage
	CONFIG_BOOT_USB_STORAGE=n enable_boot_usb_storage
	events_are ''
}
test_enabled_order() {
	load_functions
	CONFIG_BOOT_USB_STORAGE=y enable_boot_usb_storage
	events_are $'usb\nstorage\n'
}
test_measure_once() {
	export TEST_REAL_MODULES=y CONFIG_BOOT_USB_STORAGE=y CONFIG_LINUX_USB_COMPANION_CONTROLLER=n
	if [[ ${1:-tpm1} == tpm2 ]]; then
		# Only satisfy insmod.sh's -c presence test. The sentinel is never
		# opened; all TPM commands remain the recording tpmr.sh stub.
		ln -s /dev/null "$TEST_FS/dev/tpmrm0"
		: > "$TEST_FS/bin/tpm2"
		chmod +x "$TEST_FS/bin/tpm2"
		[[ ! -e "$TEST_FS/sys/class/tpm/tpm0/pcrs" && ! -e "$TEST_FS/bin/tpm" ]]
	else
		: > "$TEST_FS/sys/class/tpm/tpm0/pcrs"
		: > "$TEST_FS/bin/tpm"
		chmod +x "$TEST_FS/bin/tpm"
	fi
	for name in ehci-hcd ehci-pci xhci-hcd xhci-pci usb-storage; do
		printf 'dummy module %s\n' "$name" > "$TEST_FS/lib/modules/$name.ko"
	done
	load_functions
	enable_boot_usb_storage
	enable_boot_usb_storage
	{
		for name in ehci-hcd ehci-pci xhci-hcd xhci-pci usb-storage; do
			printf 'tpm extend -ix 5 -if %s/lib/modules/%s.ko\nload %s\n' "$TEST_FS" "$name" "$name"
		done
	} > "$WORK/expected"
	diff -u "$WORK/expected" "$TEST_EVENTS"
}
test_measure_once_tpm2() {
	test_measure_once tpm2
}
test_detect_target() {
	export CONFIG_BOOT_USB_STORAGE=y TEST_CREATE_TARGET=y
	load_functions
	detect_boot_device
	events_are $'usb\nstorage\numount\nprobe\n'
}
test_detect_default() {
	: > "$TEST_FS/dev/target"
	load_functions
	detect_boot_device
	events_are $'umount\nprobe\n'
}
test_detect_missing() {
	export CONFIG_BOOT_USB_STORAGE=y
	load_functions
	if detect_boot_device; then return 1; fi
	grep -qx scan "$TEST_EVENTS"
	no_secret_operations
}
test_detect_load_failure() {
	export CONFIG_BOOT_USB_STORAGE=y TEST_STORAGE_FAIL=y
	load_functions
	if detect_boot_device; then return 1; fi
	# Reaching this marker proves that a loader DIE cannot kill the caller.
	event caller-alive
	events_are $'usb\nstorage\nfatal\ncaller-alive\n'
}
test_controller_failure() {
	export CONFIG_BOOT_USB_STORAGE=y TEST_USB_FAIL=y
	load_functions
	if detect_boot_device; then return 1; fi
	event caller-alive
	events_are $'usb\nfatal\ncaller-alive\n'
}
test_selector() {
	export CONFIG_BOOT_USB_STORAGE=y TEST_CREATE_TARGET=y TEST_DISK_PRESENT=y
	bash "$WORK/config-gui.sh" b
	[[ $(head -n 3 "$TEST_EVENTS") == $'usb\nstorage\nscan' ]]
	grep -qx select "$TEST_EVENTS"
	grep -qx mount "$TEST_EVENTS"
	no_secret_operations
}
test_selector_default() {
	export TEST_DISK_PRESENT=y
	: > "$TEST_FS/dev/target"
	bash "$WORK/config-gui.sh" b
	[[ $(head -n 1 "$TEST_EVENTS") == scan ]]
	! grep -Eq '^(usb|storage)$' "$TEST_EVENTS"
	no_secret_operations
}
test_selector_failure() {
	export CONFIG_BOOT_USB_STORAGE=y TEST_STORAGE_FAIL=y
	if bash "$WORK/config-gui.sh" b; then return 1; fi
	events_are $'usb\nstorage\nfatal\n'
}
test_generic() {
	export CONFIG_BOOT_USB_STORAGE=y
	load_functions
	. "$WORK/generic-function.sh"
	mount_boot
	events_are $'usb\nstorage\nmount\n'
	: > "$TEST_EVENTS"
	TEST_MOUNT_STATUS=1
	if mount_boot; then return 1; fi
	events_are $'usb\nstorage\nmount\nrecovery\n'
	: > "$TEST_EVENTS"
	TEST_STORAGE_FAIL=y
	# The real recovery path never returns to mount_boot. Match that property
	# so this check proves that module failure cannot continue to mounting.
	recovery() { event recovery; exit 73; }
	local rc
	if (mount_boot); then return 1; else rc=$?; fi
	[[ $rc == 73 ]]
	events_are $'usb\nstorage\nfatal\nrecovery\n'
}
test_toggle_cancel() {
	export TEST_ANSWER=1
	bash "$WORK/config-gui.sh" S
	events_are ''
}
test_toggle_on_off() {
	bash "$WORK/config-gui.sh" S
	events_are $'set CONFIG_BOOT_USB_STORAGE y\n'
	: > "$TEST_EVENTS"
	export CONFIG_BOOT_USB_STORAGE=y
	bash "$WORK/config-gui.sh" S
	events_are $'set CONFIG_BOOT_USB_STORAGE n\n'
}
test_toggle_persistence() {
	export TEST_REAL_CONFIG=y
	printf 'export CONFIG_BOOT_USB_STORAGE="n"\nexport TEST_UNRELATED="retained"\n' >> "$TEST_FS/etc/config"
	load_functions
	combine_configs
	. "$TEST_FS/tmp/config"
	[[ "$CONFIG_BOOT_USB_STORAGE" == n ]]

	# Use actual config-gui -> set_user_config -> set_config/replace_config
	# -> combine_configs. A new process must see each previous toggle.
	bash "$WORK/config-gui.sh" S
	[[ $(grep -c '^export CONFIG_BOOT_USB_STORAGE=' "$TEST_FS/etc/config.user") == 1 ]]
	grep -qx 'export CONFIG_BOOT_USB_STORAGE="y"' "$TEST_FS/etc/config.user"
	[[ $(load_config_value CONFIG_BOOT_USB_STORAGE) == y ]]
	[[ "$CONFIG_BOOT_USB_STORAGE" == n ]] # child did not mutate its parent
	. "$TEST_FS/tmp/config"
	[[ "$CONFIG_BOOT_USB_STORAGE" == y && "$TEST_UNRELATED" == retained ]]

	bash "$WORK/config-gui.sh" S
	[[ $(grep -c '^export CONFIG_BOOT_USB_STORAGE=' "$TEST_FS/etc/config.user") == 1 ]]
	grep -qx 'export CONFIG_BOOT_USB_STORAGE="n"' "$TEST_FS/etc/config.user"
	[[ $(load_config_value CONFIG_BOOT_USB_STORAGE) == n ]]
	. "$TEST_FS/tmp/config"
	[[ "$CONFIG_BOOT_USB_STORAGE" == n && "$TEST_UNRELATED" == retained ]]
	[[ "$CONFIG_BOOT_DEV" == "$TEST_FS/dev/target" ]]
	events_are ''
}
test_pcr5_policy() {
	load_functions
	pcrf="$WORK/pcrf"
	export CONFIG_BOOT_USB_STORAGE=y
	. "$WORK/pcr5.sh"
	events_are "tpm pcrread -a 5 $pcrf"$'\n'
	: > "$TEST_EVENTS"
	unset CONFIG_BOOT_USB_STORAGE
	. "$WORK/pcr5.sh"
	events_are $'tpm calcfuturepcr 5\n'
	: > "$TEST_EVENTS"
	CONFIG_USER_USB_KEYBOARD=y
	. "$WORK/pcr5.sh"
	events_are "tpm pcrread -a 5 $pcrf"$'\n'
}

PASS=0
FAIL=0
for test in test_defaults test_enabled_order test_measure_once test_measure_once_tpm2 test_detect_target \
	test_detect_default test_detect_missing test_detect_load_failure test_controller_failure \
	test_selector test_selector_default test_selector_failure test_generic \
	test_toggle_cancel test_toggle_on_off test_toggle_persistence test_pcr5_policy; do
	reset_fixture
	# An independent shell keeps set -e effective inside the test. Running a
	# test function as an if-condition would suppress errexit in all its callees.
	export -f "$test" test_measure_once events_are no_secret_operations load_functions
	if bash -e -o pipefail -c "$test" > "$WORK/result" 2>&1; then
		printf 'PASS %s\n' "$test"
		PASS=$((PASS + 1))
	else
		printf 'FAIL %s\n' "$test"
		cat "$WORK/result"
		FAIL=$((FAIL + 1))
	fi
done
printf '\n%d passed; %d failed\n' "$PASS" "$FAIL"
[[ $FAIL == 0 ]]
