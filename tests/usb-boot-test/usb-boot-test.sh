#!/bin/bash
# Host-only regression tests: no real devices, mounts, TPM or firmware access.
set -e -o pipefail

REPO=${HEADS_SOURCE_ROOT:-$(cd "$(dirname "$0")/../.." && pwd)}
# Fixture paths are embedded in generated shell scripts. Use a shell-safe prefix.
WORK=$(mktemp -d "/tmp/heads-usb-boot-test.XXXXXXXX")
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

# The OEM main body contains reset operations. Emit a slice only after both
# exact boundary lines have been seen once, in order; exclude the end line.
checked_slice() {
	awk -v start="$2" -v stop="$3" '
		$0 == start { first = NR; starts++ }
		$0 == stop  { last = NR; stops++ }
		first && !last { body[++n] = $0 }
		END {
			if (starts != 1 || stops != 1 || first >= last) {
				print "Invalid OEM test boundaries: " start " / " stop > "/dev/stderr"
				exit 1
			}
			for (i = 1; i <= n; i++) print body[i]
		}
	' "$1"
}
fixture_copy "$REPO/initrd/etc/functions.sh" "$TEST_FS/etc/functions.sh"
fixture_copy "$REPO/initrd/bin/config-gui.sh" "$WORK/config-gui.sh"
fixture_copy "$REPO/initrd/bin/kexec-boot.sh" "$WORK/kexec-boot.sh"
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
# Include the actual DUK preflight up to LVM activation. Never enter key management.
checked_slice "$REPO/initrd/bin/kexec-seal-key.sh" 'paramsdir=$1' 'if [ -r "$KEY_LVM" ]; then' > "$WORK/seal-start.orig"
fixture_copy "$WORK/seal-start.orig" "$WORK/seal-start.sh"
checked_slice "$REPO/initrd/bin/kexec-save-key.sh" '#!/bin/bash' '# try to switch to rw mode' > "$WORK/save-start.orig"
fixture_copy "$WORK/save-start.orig" "$WORK/save-start.sh"

# Exercise the real OEM error trap, DIE and boot-selection decision in a
# separate test shell. Never source the complete reset script.
oem="$REPO/initrd/bin/oem-factory-reset.sh"
[[ $(grep -c '^DIE() {' "$oem") == 1 ]]
grep -Fx 'trap "exit 1" TERM' "$oem" > "$WORK/oem-error.sh"
grep -Fx 'export TOP_PID=$$' "$oem" >> "$WORK/oem-error.sh"
awk '/^DIE\(\) \{/ {copy=1} copy {print} copy && /^}/ {exit}' "$oem" >> "$WORK/oem-error.sh"
awk '/^whiptail_error_die\(\) \{/ {copy=1} copy {print} copy && /^}/ {exit}' "$oem" >> "$WORK/oem-error.sh"
checked_slice "$oem" 'mount_boot() {' 'reset_nk3_secret_app() {' > "$WORK/oem-mount.orig"
checked_slice "$oem" '# update configs' \
	'if [ -n "$luks_new_Disk_Recovery_Key_desired" -a -n "$luks_new_Disk_Recovery_Key_passphrase_desired" ]; then' \
	| sed -n '1,/^fi$/p' > "$WORK/oem-save.orig"
# Only this isolated function runs; GPG, TPM and boot-option setup are stubbed.
awk '/^generate_checksums\(\) \{/ {copy=1} copy {print} copy && /^}/ {exit}' "$oem" > "$WORK/oem-write.orig"
awk '/^set_default_boot_option\(\) \{/ {copy=1} copy {print} copy && /^}/ {exit}' "$oem" > "$WORK/oem-default.orig"
fixture_copy "$WORK/oem-default.orig" "$WORK/oem-default.sh"
fixture_copy "$REPO/initrd/bin/kexec-parse-bls.sh" "$WORK/parse-bls.sh"
fixture_copy "$WORK/oem-save.orig" "$WORK/oem-save.sh"
fixture_copy "$WORK/oem-write.orig" "$WORK/oem-write.sh"
checked_slice "$oem" '#Make sure /boot is mounted if board config defines default' '# Clear the screen' >> "$WORK/oem-mount.orig"
checked_slice "$oem" 'STATUS "Detecting and setting boot device"' '# Action time...' > "$WORK/oem-boot.orig"
fixture_copy "$WORK/oem-mount.orig" "$WORK/oem-mount.sh"
fixture_copy "$WORK/oem-boot.orig" "$WORK/oem-boot.sh"
bash -n "$WORK/oem-mount.sh"
bash -n "$WORK/oem-error.sh"
bash -n "$WORK/oem-boot.sh"

cat > "$WORK/stubs.sh" <<'STUBS'
event() { printf '%s\n' "$*" >> "$TEST_EVENTS"; }
TRACE_FUNC() { :; }
DEBUG() { :; }
STATUS() { :; }
STATUS_OK() { :; }
INFO() { :; }
LOG() { :; }
WARN() { event warning; }
if [[ ${TEST_REAL_DIE:-n} == y ]]; then
	INPUT() { event prompt; }
else
	DIE() { event fatal; exit 71; }
fi
recovery() { event recovery; return 1; }
mount() { event mount; return "${TEST_MOUNT_STATUS:-0}"; }
umount() {
	event umount
	[[ -z ${HANDOFF_BOOT:-} || $1 == "$HANDOFF_BOOT" ]] || return 1
	return "${TEST_UMOUNT_STATUS:-0}"
}
fdisk() { event scan; [[ ${TEST_DISK_PRESENT:-n} != y ]] || printf 'Disk %s/dev/target: 1 GB\n' "$TEST_FS"; }
device_has_partitions() { return 1; }
if [[ ${TEST_REAL_PROBE:-n} != y ]]; then
	mount_possible_boot_device() { event probe; [[ -e $1 ]] || return 1; return "${TEST_PROBE_STATUS:-0}"; }
fi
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
	rm -rf -- "$TEST_FS/boot" "$WORK/original-boot"
	mkdir "$TEST_FS/boot"
	rm -f -- "$TEST_FS"/tmp/boot-usb-pending.* "$TEST_FS/dev/oem-alias"
	rm -f -- "$TEST_FS/dev/target" "$TEST_FS/dev/unrelated" "$TEST_FS/dev/external1" "$TEST_FS/dev/tpmrm0" \
		"$TEST_FS/sys/class/tpm/tpm0/pcrs" "$TEST_FS/bin/tpm" "$TEST_FS/bin/tpm2"
	: > "$TEST_FS/etc/config.user"
	unset CONFIG_BOOT_USB_STORAGE CONFIG_USER_USB_KEYBOARD CONFIG_USB_KEYBOARD_REQUIRED _USB_ENABLED MODULE_PCR
	export CONFIG_BOOT_DEV="$TEST_FS/dev/target"
	export TEST_REAL_CONFIG=n TEST_REAL_MODULES=n TEST_REAL_PROBE=n TEST_USB_FAIL=n TEST_STORAGE_FAIL=n TEST_CREATE_TARGET=n
	export TEST_DISK_PRESENT=n TEST_PROBE_STATUS=0 TEST_MOUNT_STATUS=0 TEST_ANSWER=0
	printf 'CONFIG_BASIC=n\nCONFIG_BOOT_DEV="%s/dev/target"\n' "$TEST_FS" > "$TEST_FS/etc/config"
	cp "$TEST_FS/etc/config" "$TEST_FS/tmp/config"
}
events_are() { diff -u <(printf '%s' "$1") "$TEST_EVENTS"; }
no_secret_operations() { ! grep -Eq '^(recovery|tpm|load|fatal)( |$)' "$TEST_EVENTS"; }
load_functions() { . "$TEST_FS/etc/functions.sh"; }
assert_one_second_polls() {
	local count=$1 poll
	diff -u <(for ((poll=0; poll<count; poll++)); do echo 'sleep 1'; done) \
		<(grep '^sleep' "$TEST_EVENTS")
}

test_defaults() {
	load_functions
	enable_boot_usb_storage
	CONFIG_BOOT_USB_STORAGE=n enable_boot_usb_storage
	events_are ''
}
test_oem_slice_boundaries() {
	local input="$WORK/slice-input" output="$WORK/slice-output" invalid
	printf '%s\n' before from body until after > "$input"
	checked_slice "$input" from until > "$output"
	diff -u <(printf '%s\n' from body) "$output"
	for invalid in $'until\nfrom\nbody' $'from\nbody' $'body\nuntil' $'from\nfrom\nuntil' $'from\nuntil\nuntil'; do
		printf '%s\n' "$invalid" > "$input"
		if checked_slice "$input" from until > "$output" 2>/dev/null; then return 1; fi
		[[ ! -s $output ]]
	done
}
test_enabled_order() {
	load_functions
	CONFIG_BOOT_USB_STORAGE=y enable_boot_usb_storage
	events_are $'usb\nstorage\n'
}
test_optional_load_never_prompts() {
	export TEST_REAL_MODULES=y TEST_REAL_DIE=y CONFIG_BOOT_USB_STORAGE=y
	load_functions
	rm -f "$TEST_FS/lib/modules/ehci-hcd.ko"
	if enable_boot_usb_storage --load-only; then return 1; fi
	if grep -Fxq prompt "$TEST_EVENTS"; then return 1; fi
	# A mandatory call to the same executable still uses the normal prompt.
	if insmod.sh "$TEST_FS/lib/modules/ehci-hcd.ko"; then return 1; fi
	grep -Fxq prompt "$TEST_EVENTS"
}
test_seal_preflight() {
	local mode=$1
	export CONFIG_BOOT_USB_STORAGE=y
	load_functions
	echo "$TEST_FS/dev/internal 31" > "$TEST_FS/boot/kexec_key_devices.txt"
	if [[ $mode == retry || $mode == toggle || $mode == save ]]; then
		mkdir -p "$TEST_FS/boot/grub"
		printf '%s %s ext4 ro 0 0\n' "$TEST_FS/dev/internal" "$TEST_FS/boot" > "$TEST_FS/proc/mounts"
		TEST_STORAGE_FAIL=y detect_boot_device --normal-boot
		# A later attempt can load the modules for discovery, but cannot undo
		# a possible PCR extension made before the first insmod failed.
		enable_boot_usb_storage --load-only
		if [[ $mode == toggle ]]; then export CONFIG_BOOT_USB_STORAGE=n; fi
	elif [[ $mode == failure ]]; then
		export TEST_STORAGE_FAIL=y
	elif [[ $mode == disabled ]]; then
		export CONFIG_BOOT_USB_STORAGE=n TEST_STORAGE_FAIL=y
	fi
	local rc=0
	if [[ $mode == save ]]; then
		printf '%s\n' 'CONFIG_BOOT_USB_STORAGE=y' >> "$TEST_FS/tmp/config"
		bash -ec '. "$WORK/save-start.sh" -p "$TEST_FS/boot" "$TEST_FS/dev/internal"; event accepted' || rc=$?
	else
		bash -ec '. "$TEST_FS/etc/functions.sh"; . "$WORK/seal-start.sh" "$TEST_FS/boot"; event accepted' || rc=$?
	fi
	case $mode in
	retry|failure|toggle|save)
		[[ $rc == 71 ]]
		! grep -Fxq accepted "$TEST_EVENTS" ;;
	stable) [[ $rc == 0 ]]; events_are $'usb\nstorage\naccepted\n' ;;
	disabled) [[ $rc == 0 ]]; events_are $'accepted\n' ;;
	esac
}
test_seal_after_failed_discovery() { test_seal_preflight retry; }
test_seal_after_toggle_with_partial_measurements() { test_seal_preflight toggle; }
test_save_after_failed_discovery() { test_seal_preflight save; }
test_seal_with_unavailable_usb() { test_seal_preflight failure; }
test_seal_with_usb_ready() { test_seal_preflight stable; }
test_seal_with_usb_disabled() { test_seal_preflight disabled; }
test_measure_once() {
	local expected_pcr=${2:-5}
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
	if [[ ${3:-} == mounted ]]; then
		mkdir -p "$TEST_FS/boot/grub"
		printf '%s %s ext4 ro 0 0\n' "$TEST_FS/dev/internal" "$TEST_FS/boot" > "$TEST_FS/proc/mounts"
		detect_boot_device
		detect_boot_device
		[[ $CONFIG_BOOT_DEV == "$TEST_FS/dev/internal" ]]
	else
		enable_boot_usb_storage
		enable_boot_usb_storage
	fi
	{
		for name in ehci-hcd ehci-pci xhci-hcd xhci-pci usb-storage; do
			printf 'tpm extend -ix %s -if %s/lib/modules/%s.ko\nload %s\n' "$expected_pcr" "$TEST_FS" "$name" "$name"
		done
	} > "$WORK/expected"
	diff -u "$WORK/expected" "$TEST_EVENTS"
}
test_measure_once_tpm2() {
	test_measure_once tpm2
}
test_module_pcr_override() {
	export MODULE_PCR=7
	test_measure_once tpm2 7
}
test_mounted_boot_keeps_module_measurements() {
	test_measure_once tpm2 5 mounted
}
test_mounted_boot_survives_usb_failure() {
	export CONFIG_BOOT_USB_STORAGE=y TEST_STORAGE_FAIL=y
	mkdir -p "$TEST_FS/boot/grub"
	printf '%s %s ext4 ro 0 0\n' "$TEST_FS/dev/internal" "$TEST_FS/boot" > "$TEST_FS/proc/mounts"
	load_functions
	detect_boot_device
	[[ $CONFIG_BOOT_DEV == "$TEST_FS/dev/internal" ]]
	grep -qx storage "$TEST_EVENTS"
	! grep -Eq '^(umount|scan|probe)$' "$TEST_EVENTS"
}
test_oem_discovery_loader_failure_skips_boot() {
	export CONFIG_BOOT_USB_STORAGE=y TEST_REAL_MODULES=y CONFIG_LINUX_USB_COMPANION_CONTROLLER=n
	load_functions
	. "$WORK/oem-error.sh"
	[[ $TOP_PID == "$BASHPID" ]]
	local oem_die
	oem_die=$(declare -f DIE)
	insmod.sh() { event "attempt ${1##*/}"; [[ ${1##*/} != usb-storage.ko ]]; }
	SKIP_BOOT=n
	. "$WORK/oem-boot.sh"
	[[ $SKIP_BOOT == y && $(declare -f DIE) == "$oem_die" ]]
	grep -qx 'attempt usb-storage.ko' "$TEST_EVENTS"
	! grep -Eq '^(umount|scan|probe)$' "$TEST_EVENTS"
}
# Run only the two OEM preflight decisions. A disk becomes visible after the
# storage loader, with its own metadata and boot tree. No reset actions run.
oem_inspection_case() {
	local mode=$1 status=0 source_device
	if [[ $mode == blank ]]; then
		[[ -z $(ls -A "$TEST_FS/boot") ]] || return 1
	fi
	export CONFIG_BOOT_USB_STORAGE=y
	load_functions
	report_integrity_measurements() { event report; }
	whiptail_error_die() { event refused; exit 1; }
	DIE() { event refused; exit 1; }
	enable_usb_storage() {
		event "storage ${1##*/}"
		[[ $mode != loader-error ]] || return 1
		[[ $mode == missing ]] || : > "$TEST_FS/dev/target"
	}
	mount() {
		event "mount ${3##*/}"
		[[ $mode != mount-error && $3 == "$CONFIG_BOOT_DEV" && -e $3 ]] || return 1
		printf '%s %s ext4 ro 0 0\n' "$3" "$4" > "$TEST_FS/proc/mounts"
		[[ $mode == blank ]] || mkdir -p "$TEST_FS/boot/grub"
		if [[ $mode == signed ]]; then : > "$TEST_FS/boot/kexec.sig"; fi
	}
	ls() {
		if [[ $mode == unreadable && $1 == -A && $2 == "$TEST_FS/boot" ]]; then return 1; fi
		command ls "$@"
	}
	case $mode in
	foreign|alias|already-shown)
		: > "$TEST_FS/dev/unrelated"
		: > "$TEST_FS/dev/target"
		if [[ $mode == alias ]]; then
			ln -sf "$TEST_FS/dev/target" "$TEST_FS/dev/oem-alias"
			source_device="$TEST_FS/dev/oem-alias"
		elif [[ $mode == already-shown ]]; then
			source_device="$TEST_FS/dev/target"
			INTEGRITY_REPORT_ALREADY_SHOWN=1
		else
			source_device="$TEST_FS/dev/unrelated"
		fi
		printf '%s %s ext4 ro 0 0\n' "$source_device" "$TEST_FS/boot" > "$TEST_FS/proc/mounts"
		mkdir -p "$TEST_FS/boot/grub"
		: > "$TEST_FS/boot/kexec.sig"
		;;
	no-device) CONFIG_BOOT_DEV='' ;;
	disabled) CONFIG_BOOT_USB_STORAGE=n ;;
	esac
	(
		. "$WORK/oem-mount.sh" || exit $?
		event inspected
		case $mode in
		blank|new|changed)
			if [[ $mode == blank ]]; then
				# Normal discovery could find a different, bootable disk.
				assert_signable() { event fallback; return 0; }
			elif [[ $mode == changed ]]; then
				: > "$TEST_FS/dev/unrelated"
				printf '%s %s ext4 ro 0 0\n' "$TEST_FS/dev/unrelated" "$TEST_FS/boot" > "$TEST_FS/proc/mounts"
			fi
			SKIP_BOOT=n
			. "$WORK/oem-boot.sh" || exit $?
			event "skip $SKIP_BOOT"
			;;
		esac
	) || status=$?
	case $mode in
	signed)
		[[ $status == 0 ]]
		events_are $'usb\nstorage target\nmount target\nreport\ninspected\n' ;;
	new|blank)
		[[ $status == 0 ]]
		grep -Fxq 'mount target' "$TEST_EVENTS"
		grep -Fxq inspected "$TEST_EVENTS"
		if [[ $mode == blank ]]; then
			grep -Fxq 'skip y' "$TEST_EVENTS"
		else
			grep -Fxq 'skip n' "$TEST_EVENTS"
		fi
		! grep -Eq '^(report|fallback)$' "$TEST_EVENTS" ;;
	changed)
		[[ $status != 0 ]]
		grep -Fxq inspected "$TEST_EVENTS"
		grep -Fxq refused "$TEST_EVENTS"
		! grep -q '^skip ' "$TEST_EVENTS" ;;
	foreign|missing|mount-error|loader-error|unreadable)
		[[ $status != 0 ]]
		grep -Fxq refused "$TEST_EVENTS"
		! grep -Eq '^(inspected|report)$' "$TEST_EVENTS" ;;
	alias) [[ $status == 0 ]]; events_are $'report\ninspected\n' ;;
	already-shown|no-device|disabled) [[ $status == 0 ]]; events_are $'inspected\n' ;;
	esac
}

# Run the configured path with the production DIE and TERM trap in a child
# shell. Each simulated loss happens after a previous check succeeded.
oem_target_case() {
	local mode=$1 status=0 restrictions=${2:-}
	export CONFIG_BOOT_USB_STORAGE=y
	load_functions
	: > "$TEST_FS/dev/target"
	: > "$TEST_FS/dev/unrelated"
	mkdir -p "$TEST_FS/boot/grub"
	: > "$TEST_FS/boot/kexec.sig"
	printf '%s %s ext4 ro 0 0\n' "$CONFIG_BOOT_DEV" "$TEST_FS/boot" > "$TEST_FS/proc/mounts"
	if [[ $mode == loader ]]; then
		: > "$TEST_FS/proc/mounts"
	elif [[ $mode == remount-unreadable || $mode == write-protected ]]; then
		printf 'existing signature\n' > "$WORK/original.sig"
		cp "$WORK/original.sig" "$TEST_FS/boot/kexec.sig"
	elif [[ $mode == bls ]]; then
		: > "$TEST_FS/boot/grub/grub.cfg"
		mkdir -p "$TEST_FS/boot/loader/entries"
		for name in vmlinuz-a initramfs-a; do echo "$name" > "$TEST_FS/boot/$name"; done
		for prefix in "$TEST_FS/boot" ""; do
			local title=${prefix:+Prefixed}
			title=${title:-Plain}
			printf 'title %s\nlinux %s/vmlinuz-a\ninitrd %s/initramfs-a\n' \
				"$title" "$prefix" "$prefix" > "$TEST_FS/boot/loader/entries/$title.conf"
		done
		# Reverse sorting selects Prefixed ahead of Plain.
		cat > "$TEST_FS/bin/kexec-boot.sh" <<'STUB'
#!/bin/sh
[ "$3" = -e ] && [ "$4" = 'Prefixed|elf|kernel /vmlinuz-a|initrd /initramfs-a' ] && [ "$5" = -f ] || exit 99
printf '%s\n' ./vmlinuz-a ./initramfs-a
STUB
		chmod +x "$TEST_FS/bin/kexec-boot.sh"
	elif [[ $mode == bad-name ]]; then
		: > "$TEST_FS/boot/a\\b"
	fi
	export OEM_TEST_CASE=$mode OEM_TEST_RESTRICTIONS=$restrictions
	bash -c '
		. "$TEST_FS/etc/functions.sh"
		. "$WORK/oem-error.sh" || exit $?
		[[ $TOP_PID == "$BASHPID" ]] || exit 83
		ln -s "/proc/$BASHPID" "$TEST_FS/proc/$BASHPID" || exit 83
		local_whiptail_error() { event refused; }
		kill() {
			if [[ $1 == -s && $2 == TERM && $3 == "$TOP_PID" ]]; then event term-top; fi
			builtin kill "$@"
		}
		enable_usb_storage() { event storage; [[ $OEM_TEST_CASE != loader ]] || DIE "loader failed"; }
		report_integrity_measurements() { event inspected; }
		fdisk() { event scan; printf "Disk %s/dev/unrelated: 1 GB\n" "$TEST_FS"; }
		switch_mount() {
			printf "%s %s ext4 ro 0 0\n" "$TEST_FS/dev/unrelated" "$TEST_FS/boot" > "$TEST_FS/proc/mounts"
		}
		ls() {
			if [[ $OEM_TEST_CASE == remount-unreadable && $1 == -A && -f $WORK/simulate-read-error ]]; then
				command rm "$WORK/simulate-read-error"
				event transient-read-error
				return 1
			fi
			command ls "$@" || return
			if [[ $OEM_TEST_CASE == tree-loss && $1 == -d ]]; then
				: > "$TEST_FS/proc/mounts"
				command rm -f "$TEST_FS/dev/target"
			fi
		}
		rm() {
			command rm "$@" || return
			if [[ $OEM_TEST_CASE == writing && ${1##*/} == kexec.sig && ! -d "$WORK/original-boot" ]]; then
				# Replace the pathname after the first signature-file write.
				mv "$TEST_FS/boot" "$WORK/original-boot"
				mkdir -p "$TEST_FS/boot/grub"
				echo untouched > "$TEST_FS/boot/kexec.sig"
				switch_mount
			fi
		}
		print_tree() { echo tree; }
		gpg() { cat >/dev/null; echo test-signature; }
		if [[ $OEM_TEST_CASE == fatal-signature ]]; then
			gpgv.sh() { cat >/dev/null; event bad-signature; return 1; }
			SINK_LOG() { cat >/dev/null; }
		else
			check_config() { grep -Fxq test-signature "$1/kexec.sig"; }
		fi
		set_default_boot_option() { :; }
		if [[ $OEM_TEST_CASE == bls ]]; then
			. "$WORK/oem-default.sh" || exit $?
			kexec-parse-boot.sh() { :; }
			kexec-parse-bls.sh() { bash "$WORK/parse-bls.sh" "$@"; }
		fi
		mount_possible_boot_device() { event probe; [[ $1 == "$TEST_FS/dev/unrelated" ]] || return 1; switch_mount; }
		original_boot=$(stat -Lc "%d:%i" "$TEST_FS/boot")
		mkdir -p "$TEST_FS/proc/self"
		exec {sample_fd}<"$TEST_FS/boot"
		mount_id=$(awk "\$1 == \"mnt_id:\" {print \$2}" "/proc/$BASHPID/fdinfo/$sample_fd")
		exec {sample_fd}<&-
		mount_source="$CONFIG_BOOT_DEV"
		[[ $OEM_TEST_CASE != foreign-fd ]] || mount_source="$TEST_FS/dev/unrelated"
		# Two mounts can claim /boot. Only the mnt_id held by the directory fd counts.
		printf "0 1 8:2 / %s ro - ext4 %s ro\n" "$TEST_FS/boot" "$TEST_FS/dev/unrelated" > "$TEST_FS/proc/self/mountinfo"
		printf "%s 1 8:1 / %s ro%s - ext4 %s ro\n" "$mount_id" "$TEST_FS/boot" "$OEM_TEST_RESTRICTIONS" "$mount_source" >> "$TEST_FS/proc/self/mountinfo"
		mount() {
			event "mount $*"
			local require_rw=n
			if [[ $1 == -w ]]; then require_rw=y; shift; fi
			if [[ $2 == remount,* ]]; then
				local flags= flag direction
				case ",$2," in *,rw,*) direction=rw ;; *,ro,*) direction=ro ;; *) return 98 ;; esac
				for flag in noexec nodev nosuid; do
					case ",$2," in *",$flag,"*) flags+=",$flag" ;; esac
				done
				if [[ $(stat -Lc "%d:%i" "$4") == "$original_boot" ]]; then
					event "original $direction$flags"
				else
					event "replacement ${2#remount,}"
				fi
				if [[ $direction == rw && $OEM_TEST_CASE == write-protected ]]; then
					# BusyBox can retry a failed rw remount as ro unless -w was explicit.
					[[ $require_rw == n ]] || return 1
					event fallback-ro
				elif [[ $direction == rw && $OEM_TEST_CASE == remount-loss ]]; then
					mv "$TEST_FS/boot" "$WORK/original-boot"
					mkdir -p "$TEST_FS/boot/grub"
					echo untouched > "$TEST_FS/boot/kexec.sig"
					switch_mount
				elif [[ $direction == rw && $OEM_TEST_CASE == remount-unreadable ]]; then
					touch "$WORK/simulate-read-error"
				fi
			fi
		}
		busybox() {
			[[ $1 == mount ]] || return 99
			shift
			mount "$@"
		}
		escape_zero() { cat; }
		recovery() { event bad-name; exit 72; }
		replace_config() { event "save ${3##*/}"; }
		combine_configs() { :; }
		. "$WORK/oem-mount.sh" || exit $?
		SKIP_BOOT=n
		. "$WORK/oem-boot.sh" || exit $?
		[[ $SKIP_BOOT == n ]] || exit 77
		[[ $OEM_TEST_CASE != before-save ]] || switch_mount
		. "$WORK/oem-save.sh" || exit $?
		[[ $OEM_TEST_CASE != before-write ]] || switch_mount
		. "$WORK/oem-write.sh" || exit $?
		generate_checksums || exit $?
		event finish
	' || status=$?
	if [[ $mode == stable ]]; then
		[[ $status == 0 ]]
		grep -Fxq test-signature "$TEST_FS/boot/kexec.sig"
		grep -Fxq 'save target' "$TEST_EVENTS"
		grep -Fxq "original rw$restrictions" "$TEST_EVENTS"
		grep -Fxq "original ro$restrictions" "$TEST_EVENTS"
		grep -Fxq finish "$TEST_EVENTS"
	elif [[ $mode == bls ]]; then
		[[ $status == 0 ]]
		for title in Prefixed Plain; do
			grep -Fxq "$title|elf|kernel /vmlinuz-a|initrd /initramfs-a" "$TEST_FS/tmp/kexec_options.txt"
		done
		(cd "$TEST_FS/boot" && sha256sum ./vmlinuz-a ./initramfs-a | cmp - kexec_default_hashes.txt)
		rm -f "$TEST_FS/boot/grub/grub.cfg"
	elif [[ $mode == writing ]]; then
		[[ $status == 1 && -d "$WORK/original-boot" ]]
		grep -Fxq 'save target' "$TEST_EVENTS"
		grep -Fxq refused "$TEST_EVENTS"
		grep -Fxq untouched "$TEST_FS/boot/kexec.sig"
		[[ ! -e "$TEST_FS/boot/kexec_hashes.txt" && ! -e "$TEST_FS/boot/kexec_tree.txt" ]]
		grep -Fxq "original ro$restrictions" "$TEST_EVENTS"
		if grep -q '^replacement ' "$TEST_EVENTS"; then return 1; fi
	elif [[ $mode == fatal-signature ]]; then
		[[ $status == 1 ]]
		grep -Fxq bad-signature "$TEST_EVENTS"
		grep -Fxq "original ro$restrictions" "$TEST_EVENTS"
		! grep -Fxq finish "$TEST_EVENTS"
	elif [[ $mode == bad-name ]]; then
		command rm -f "$TEST_FS/boot/a\\b"
		[[ $status == 72 ]]
		grep -Fxq bad-name "$TEST_EVENTS"
	else
		[[ $status == 1 && -f "$TEST_FS/boot/kexec.sig" ]]
		grep -Fxq refused "$TEST_EVENTS"
		case $mode in
			foreign-fd)
				if grep -q '^mount .*remount' "$TEST_EVENTS"; then return 1; fi ;;
			write-protected)
				grep -Fxq "original rw$restrictions" "$TEST_EVENTS"
				grep -Fxq "original ro$restrictions" "$TEST_EVENTS"
				cmp "$WORK/original.sig" "$TEST_FS/boot/kexec.sig"
				if grep -Fxq fallback-ro "$TEST_EVENTS"; then return 1; fi ;;
			remount-loss|remount-unreadable)
				grep -Fxq "original rw$restrictions" "$TEST_EVENTS"
				grep -Fxq "original ro$restrictions" "$TEST_EVENTS"
				if grep -q '^replacement ' "$TEST_EVENTS"; then return 1; fi
				if [[ $mode == remount-unreadable ]]; then
					grep -Fxq transient-read-error "$TEST_EVENTS"
					cmp "$WORK/original.sig" "$TEST_FS/boot/kexec.sig"
				else
					grep -Fxq untouched "$TEST_FS/boot/kexec.sig"
				fi ;;
			loader)
				grep -Fxq storage "$TEST_EVENTS"
				grep -Fxq term-top "$TEST_EVENTS"
				if grep -Fxq inspected "$TEST_EVENTS"; then return 1; fi ;;
			tree-loss|before-save)
				grep -Fxq inspected "$TEST_EVENTS"
				if grep -q '^save ' "$TEST_EVENTS"; then return 1; fi ;;
			*) grep -Fxq 'save target' "$TEST_EVENTS" ;;
		esac
		! grep -Eq '^(scan|probe|finish|save unrelated)$' "$TEST_EVENTS"
	fi
}
test_oem_fatal_signature_restores_ro() { oem_target_case fatal-signature ,noexec,nodev,nosuid; }
test_oem_configured_loader_failure_is_fatal() { oem_target_case loader; }
test_oem_configured_mount_lost_after_tree_check() { oem_target_case tree-loss; }
test_oem_configured_mount_changed_before_save() { oem_target_case before-save; }
test_oem_configured_mount_changed_before_write() { oem_target_case before-write; }
test_oem_configured_mount_changed_during_remount() { oem_target_case remount-loss ,noexec; }
test_oem_unreadable_after_rw_restores_ro() { oem_target_case remount-unreadable; }
test_oem_refuses_write_protected_boot_before_signing() { oem_target_case write-protected ,noexec,nodev,nosuid; }
test_oem_refuses_wrong_pinned_mount() { oem_target_case foreign-fd; }
test_oem_configured_mount_replaced_while_writing() { oem_target_case writing ,noexec,nodev,nosuid; }
test_oem_remount_retains_restrictions() { oem_target_case stable ,noexec,nodev,nosuid; }
test_oem_configured_bls_paths() { oem_target_case bls; }
test_bls_path_prefix_component() {
	local boot="$TEST_FS/boot" entries="$TEST_FS/boot/loader/entries"
	local prefix suffix expected
	local -a args
	mkdir -p "$boot/grub" "$entries"
	: > "$boot/grub/grub.cfg"
	for prefix in "$boot" /boot; do
		args=("$boot/" "$boot/grub/grub.cfg" "$entries")
		[[ $prefix == "$boot" ]] || args+=("$prefix")
		for suffix in '' '-assets' '2'; do
			expected=
			[[ -z $suffix ]] || expected="$prefix$suffix"
			printf 'title Entry\nlinux %s/vmlinuz\ninitrd %s/initrd\n' \
				"$prefix$suffix" "$prefix$suffix" > "$entries/test.conf"
			bash "$WORK/parse-bls.sh" "${args[@]}" > "$WORK/bls-options"
			diff -u <(echo "Entry|elf|kernel $expected/vmlinuz|initrd $expected/initrd") "$WORK/bls-options"
		done
		printf 'title Entry\nlinux relative/vmlinuz\ninitrd /initrd\n' > "$entries/test.conf"
		bash "$WORK/parse-bls.sh" "${args[@]}" > "$WORK/bls-options"
		diff -u <(echo 'Entry|elf|kernel /grub/relative/vmlinuz|initrd /initrd') "$WORK/bls-options"
	done
	printf 'title Entry\nlinux /vmlinuz\ninitrd /initrd\n' > "$entries/test.conf"
	bash "$WORK/parse-bls.sh" "$boot" "$boot/grub/grub.cfg" "$entries" / > "$WORK/bls-options"
	diff -u <(echo 'Entry|elf|kernel /vmlinuz|initrd /initrd') "$WORK/bls-options"
}
test_oem_configured_signing_with_stable_target() { oem_target_case stable; }
test_oem_configured_signing_rejects_bad_names() { oem_target_case bad-name; }

test_oem_early_signed_usb() { oem_inspection_case signed; }
test_oem_early_unsigned_usb() { oem_inspection_case new; }
test_oem_early_blank_configured_usb_skips_other_disks() { oem_inspection_case blank; }
test_oem_early_unreadable_directory() { oem_inspection_case unreadable; }
test_oem_rejects_changed_boot_before_signing() { oem_inspection_case changed; }
test_oem_early_foreign_mount() { oem_inspection_case foreign; }
test_oem_early_missing_usb() { oem_inspection_case missing; }
test_oem_early_failed_usb_mount() { oem_inspection_case mount-error; }
test_oem_early_loader_error() { oem_inspection_case loader-error; }
test_oem_early_mounted_alias() { oem_inspection_case alias; }
test_oem_early_report_already_shown() { oem_inspection_case already-shown; }
test_oem_early_no_device() { oem_inspection_case no-device; }
test_oem_early_disabled() { oem_inspection_case disabled; }
test_detect_target() {
	export CONFIG_BOOT_USB_STORAGE=y TEST_CREATE_TARGET=y
	load_functions
	detect_boot_device
	events_are $'usb\nstorage\numount\nprobe\n'
}
# Exercise the real storage wait while the first visible disk is unrelated.
configured_device_case() {
	local arrival=$1 module=$2 expected=$3 ticks=0
	export TEST_REAL_MODULES=y
	load_functions
	: > "$TEST_FS/dev/unrelated"
	if [[ $module == loaded ]]; then printf 'usb_storage 0 0\n' > "$WORK/loaded"; fi
	insmod.sh() { event "load ${1##*/}"; }
	list_usb_storage() { printf '%s/dev/unrelated\n' "$TEST_FS"; }
	sleep() {
		event "sleep $*"
		ticks=$((ticks + 1))
		if [[ $ticks == "$arrival" ]]; then : > "$TEST_FS/dev/target"; fi
	}
	fdisk() { event scan; printf 'Disk %s/dev/unrelated: 1 GB\n' "$TEST_FS"; }
	mount_possible_boot_device() { event "probe ${1##*/}"; [[ -e $1 ]]; }
	detect_boot_device
	[[ $CONFIG_BOOT_DEV == "$TEST_FS/dev/$expected" ]]
	grep -qx "probe $expected" "$TEST_EVENTS"
}
test_late_configured_device() {
	export CONFIG_BOOT_USB_STORAGE=y
	configured_device_case 2 new target
	assert_one_second_polls 2
	! grep -qx scan "$TEST_EVENTS"
}
test_disconnected_configured_device() {
	export CONFIG_BOOT_USB_STORAGE=y
	configured_device_case never loaded unrelated
	assert_one_second_polls 8
	grep -qx scan "$TEST_EVENTS"
}
test_usb_option_off_skips_target_wait() {
	unset CONFIG_BOOT_USB_STORAGE
	configured_device_case never new unrelated
	! grep -Eq '^(sleep|load )' "$TEST_EVENTS"
}
test_immediate_configured_device() {
	export CONFIG_BOOT_USB_STORAGE=y
	: > "$TEST_FS/dev/target"
	configured_device_case never loaded target
	! grep -Eq '^(sleep|scan)' "$TEST_EVENTS"
}
# The first scan sees another disk but its filesystem has no boot tree.
# A partition suitable for boot appears later, on the same simulated clock
# used while waiting for the configured path.
late_fallback_case() {
	local configured_at=$1 usb_at=$2
	local ready_at=${3:-$usb_at} boot_node=${4:-external1} tick=0 budget=8
	local configured_node=${CONFIG_BOOT_DEV##*/}
	export CONFIG_BOOT_USB_STORAGE=${CONFIG_BOOT_USB_STORAGE:-y} TEST_REAL_MODULES=y TEST_REAL_PROBE=y _USB_ENABLED=y
	[[ $CONFIG_BOOT_USB_STORAGE == y ]] || budget=0
	printf 'usb_storage 0 0\n' > "$WORK/loaded"
	: > "$TEST_FS/dev/unrelated"
	if [[ -z $configured_at ]]; then
		CONFIG_BOOT_DEV=''
	elif ((configured_at == 0)); then
		: > "$CONFIG_BOOT_DEV"
	fi
	if ((usb_at == 0)); then : > "$TEST_FS/dev/external1"; fi
	load_functions
	sleep() {
		event "sleep $*"
		tick=$((tick + 1))
		if [[ -n $configured_at ]] && ((tick == configured_at)); then : > "$CONFIG_BOOT_DEV"; fi
		if ((tick == usb_at)); then : > "$TEST_FS/dev/external1"; fi
	}
	list_usb_storage() {
		event usb-list
		printf '%s\n' "$TEST_FS/dev/unrelated"
		if [[ -e "$TEST_FS/dev/external1" ]]; then printf '%s\n' "$TEST_FS/dev/${USB_LIST_NODE:-external1}"; fi
	}
	fdisk() {
		if [[ $# == 1 ]]; then
			printf 'Disk %s/dev/unrelated: 1 GB\n' "$TEST_FS"
			if [[ ${FDISK_OMITS_USB:-n} != y && -e "$TEST_FS/dev/external1" ]]; then
				printf 'Disk %s/dev/external1: 1 GB\n' "$TEST_FS"
			fi
		fi
	}
	cryptsetup() { return 1; }
	find_lvm_vg_name() { return 1; }
	blockdev() {
		if [[ -n ${EARLY_SIZE:-} && $2 -ef $TEST_FS/dev/$boot_node ]]; then
			event "size ${2##*/}"
			if ((tick < ready_at)); then
				[[ $EARLY_SIZE != error ]] || return 1
				echo "$EARLY_SIZE"
				return
			fi
		fi
		echo 8192
	}
	mount() {
		event "probe ${3##*/}"
		[[ $2 == ro && -e $3 ]] || return 1
		if [[ $3 -ef $TEST_FS/dev/$boot_node ]]; then
			((tick >= ready_at)) || return 1
			mkdir "$TEST_FS/boot/grub"
		elif [[ ${INTERNAL_BOOT:-n} == y && $3 == "$TEST_FS/dev/unrelated" ]]; then
			mkdir "$TEST_FS/boot/grub"
		fi
	}
	umount() { rm -f -- "$TEST_FS/boot/grub/grub.cfg"
	if [[ -d "$TEST_FS/boot/grub" ]]; then rmdir "$TEST_FS/boot/grub"; fi; }
	if ((ready_at <= budget)); then
		detect_boot_device --normal-boot
		[[ $CONFIG_BOOT_DEV == "$TEST_FS/dev/$boot_node" && -d $TEST_FS/boot/grub ]]
	elif [[ ${INTERNAL_BOOT:-n} == y ]]; then
		detect_boot_device --normal-boot
		[[ $CONFIG_BOOT_DEV == "$TEST_FS/dev/unrelated" && -d $TEST_FS/boot/grub ]]
	else
		if detect_boot_device --normal-boot; then return 1; fi
		[[ $CONFIG_BOOT_DEV == "${configured_at:+$TEST_FS/dev/$configured_node}" ]]
	fi
	assert_one_second_polls "$((ready_at < budget ? ready_at : budget))"
	if [[ $boot_node != "$configured_node" ]]; then
		local expected_target_probes=0
		if [[ -n $configured_at ]] && ((configured_at <= budget)); then expected_target_probes=1; fi
		[[ $(grep -cx "probe $configured_node" "$TEST_EVENTS") == "$expected_target_probes" ]]
	fi
	if [[ $boot_node == "$configured_node" ]] && ((ready_at <= budget)); then
		! grep -Fxq 'probe unrelated' "$TEST_EVENTS"
	else
		[[ $(grep -cx 'probe unrelated' "$TEST_EVENTS") == 1 ]]
	fi
}
test_configured_usb_precedes_ready_internal_disk() {
	INTERNAL_BOOT=y EARLY_SIZE=0 late_fallback_case 0 9 2 target
	[[ $(grep -cx 'size target' "$TEST_EVENTS") == 3 ]]
}
test_internal_boot_after_configured_usb_timeout() {
	INTERNAL_BOOT=y EARLY_SIZE=0 late_fallback_case 0 9 9 target
	[[ $(grep -cx 'size target' "$TEST_EVENTS") == 9 ]]
}
test_late_fallback_after_unbootable_partition() { late_fallback_case 0 2; }
test_fallback_at_last_poll() { late_fallback_case 6 8; }
test_unavailable_fallback_shares_wait_limit() { late_fallback_case 6 9; }
test_unconfigured_late_usb_boot() { late_fallback_case '' 2; }
test_unconfigured_usb_at_scan() { late_fallback_case '' 0; }
test_usb_only_at_scan() { FDISK_OMITS_USB=y late_fallback_case '' 0; }
test_usb_only_after_configured_timeout() { FDISK_OMITS_USB=y late_fallback_case 9 8; }
test_transient_fdisk_device_listed_by_alias() {
	ln -s "$TEST_FS/dev/external1" "$TEST_FS/dev/oem-alias"
	USB_LIST_NODE=oem-alias late_fallback_case '' 0 2 oem-alias
	[[ $(grep -cx 'probe external1' "$TEST_EVENTS") == 1 ]]
	[[ $(grep -cx 'probe oem-alias' "$TEST_EVENTS") == 2 ]]
}
test_unconfigured_usb_timeout() { late_fallback_case '' 9; }
test_transient_usb_mount_at_initial_scan() {
	late_fallback_case '' 0 1
	[[ $(grep -cx 'probe external1' "$TEST_EVENTS") == 2 ]]
}
test_transient_usb_mount_after_initial_scan() {
	late_fallback_case '' 6 8
	[[ $(grep -cx 'probe external1' "$TEST_EVENTS") == 3 ]]
}
test_transient_mount_of_configured_device() {
	# The configured name is absent from both discovery listings.
	late_fallback_case 6 9 8 target
	[[ $(grep -cx 'probe target' "$TEST_EVENTS") == 3 ]]
}
test_transient_configured_device_also_in_usb_scan() {
	ln -s "$TEST_FS/dev/external1" "$TEST_FS/dev/oem-alias"
	CONFIG_BOOT_DEV="$TEST_FS/dev/oem-alias" late_fallback_case 0 0 2 oem-alias
	[[ $(grep -cx 'probe oem-alias' "$TEST_EVENTS") == 3 ]]
	! grep -Fxq 'probe external1' "$TEST_EVENTS"
}
test_unmountable_usb_stops_after_last_poll() {
	late_fallback_case '' 0 9
	[[ $(grep -cx 'probe external1' "$TEST_EVENTS") == 9 ]]
}
test_disabled_usb_does_not_retry_mount() {
	CONFIG_BOOT_USB_STORAGE=n late_fallback_case '' 0 1
	[[ $(grep -cx 'probe external1' "$TEST_EVENTS") == 1 ]]
	! grep -Fxq usb-list "$TEST_EVENTS"
}
test_usb_size_query_recovers() {
	EARLY_SIZE=error late_fallback_case '' 0 2
	[[ $(grep -cx 'size external1' "$TEST_EVENTS") == 3 ]]
	[[ $(grep -cx 'probe external1' "$TEST_EVENTS") == 1 ]]
}
test_usb_zero_size_recovers() {
	EARLY_SIZE=0 late_fallback_case '' 0 2
	[[ $(grep -cx 'size external1' "$TEST_EVENTS") == 3 ]]
	[[ $(grep -cx 'probe external1' "$TEST_EVENTS") == 1 ]]
}
test_usb_known_small_volume_skipped_once() {
	EARLY_SIZE=4095 late_fallback_case '' 0 9
	[[ $(grep -cx 'size external1' "$TEST_EVENTS") == 1 ]]
	! grep -Fxq 'probe external1' "$TEST_EVENTS"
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
	events_are $'usb\nstorage\nwarning\ncaller-alive\n'
}
test_normal_boot_finds_internal_disk_after_usb_failure() {
	export CONFIG_BOOT_USB_STORAGE=y TEST_STORAGE_FAIL=y
	load_functions
	: > "$TEST_FS/dev/unrelated"
	fdisk() { event scan; printf 'Disk %s/dev/unrelated: 1 GB\n' "$TEST_FS"; }
	list_usb_storage() { event usb-list; }
	detect_boot_device --normal-boot
	[[ $CONFIG_BOOT_DEV == "$TEST_FS/dev/unrelated" ]]
	events_are $'usb\nstorage\nwarning\numount\nscan\nprobe\n'
}
test_signing_requires_detected_boot() {
	load_functions
	find() { event enumerate; command find "$@"; }
	export CONFIG_BOOT_USB_STORAGE=y TEST_STORAGE_FAIL=y
	if assert_signable; then return 1; fi
	events_are $'usb\nstorage\nwarning\n'
	: > "$TEST_EVENTS"
	export TEST_STORAGE_FAIL=n TEST_CREATE_TARGET=y
	assert_signable
	events_are $'usb\nstorage\numount\nprobe\nenumerate\n'
}
test_controller_failure() {
	export CONFIG_BOOT_USB_STORAGE=y TEST_USB_FAIL=y
	load_functions
	if detect_boot_device; then return 1; fi
	event caller-alive
	events_are $'usb\nwarning\ncaller-alive\n'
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
	if grep -Eq '^(usb|storage)$' "$TEST_EVENTS"; then return 1; fi
	no_secret_operations
}
test_selector_failure() {
	export CONFIG_BOOT_USB_STORAGE=y TEST_STORAGE_FAIL=y
	if bash "$WORK/config-gui.sh" b; then return 1; fi
	events_are $'usb\nstorage\nwarning\n'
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
}
test_generic_mount_after_usb_failure() {
	export CONFIG_BOOT_USB_STORAGE=y
	load_functions
	. "$WORK/generic-function.sh"
	# A plain failure also needs a warning from the text boot path.
	enable_usb_storage() { event storage; return 1; }
	mount() { event "mount $*"; return "$TEST_MOUNT_STATUS"; }
	recovery() { event recovery; exit 73; }
	local rc=0 expected=$'usb\nstorage\nwarning\n'"mount -o ro $TEST_FS/boot"$'\n'
	(mount_boot) || rc=$?
	events_are "$expected"
	[[ $rc == 0 ]]

	: > "$TEST_EVENTS"
	TEST_MOUNT_STATUS=1
	if (mount_boot); then return 1; else rc=$?; fi
	events_are "$expected"$'recovery\n'
	[[ $rc == 73 ]]
}
test_generic_late_configured_device() {
	export CONFIG_BOOT_USB_STORAGE=y TEST_REAL_MODULES=y _USB_ENABLED=y
	printf 'usb_storage 0 0\n' > "$WORK/loaded"
	load_functions
	. "$WORK/generic-function.sh"
	sleep() { event "sleep $*"; : > "$CONFIG_BOOT_DEV"; }
	mount() { event mount; [[ -e "$CONFIG_BOOT_DEV" ]]; }
	mount_boot
	events_are $'sleep 1\nmount\n'
}
test_generic_usb_disabled() {
	export CONFIG_BOOT_USB_STORAGE=n
	load_functions
	. "$WORK/generic-function.sh"
	mount_boot
	events_are $'mount\n'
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
test_usb_removal_pause() {
	local scenario=$1 expected=$2 expected_status=${3:-0} rc=0
	local device="$TEST_FS/sys/devices/pci0000:00/usb2/2-1/block/sdb/sdb3"
	export CONFIG_TPM=y CONFIG_BRAND_NAME=Test CONFIG_BOOT_USB_STORAGE=y CONFIG_BOOT_USB_REMOVE_PAUSE=y
	export HEADS_TTY=/dev/tty HANDOFF_BOOT="$TEST_FS/boot"
	export HANDOFF_ENTRY='Qubes|xen|kernel /xen|module /vmlinuz root=test|module /initrd.img'
	export PATH="$WORK/handoff-bin:$PATH"
	local -a flags=()
	mkdir -p "$WORK/handoff-bin" "$TEST_FS/sys/dev/block" "$TEST_FS/proc/self"
	# Record every kexec command, including the final exec. Never call host kexec.
	cat > "$WORK/handoff-bin/kexec" <<'STUB'
#!/bin/sh
printf 'kexec %s\n' "$1" >> "$TEST_EVENTS"
case "$1" in
-l) exit "${TEST_LOAD_STATUS:-0}" ;;
-u|-e) exit 0 ;;
*) exit 99 ;;
esac
STUB
	chmod +x "$WORK/handoff-bin/kexec"
	case "$scenario" in
	internal) device="$TEST_FS/sys/devices/pci0000:00/nvme/nvme0n1p3" ;;
	disabled) unset CONFIG_BOOT_USB_REMOVE_PAUSE ;;
	storage-off) CONFIG_BOOT_USB_STORAGE=n ;;
	non-xen) HANDOFF_ENTRY='memtest|elf|kernel /vmlinuz' ;;
	dry-run) flags=(-i) ;;
	load-failed) export TEST_LOAD_STATUS=1 ;;
	unmount-failed) export TEST_UMOUNT_STATUS=1 ;;
	esac
	mkdir -p "$device"
	ln -sfn "$device" "$TEST_FS/sys/dev/block/8:3"
	touch "$HANDOFF_BOOT/"{xen,vmlinuz,initrd.img}
	printf '10 1 8:3 / %s ro - ext4 /dev/sdb3 ro\n' "$HANDOFF_BOOT" > "$TEST_FS/proc/self/mountinfo"
	if [[ $scenario == unknown || $scenario == dry-run ]]; then : > "$TEST_FS/proc/self/mountinfo"; fi
	if [[ $scenario == usb || $scenario == eof || $scenario == term ]]; then
		# Start the loader only after an early Enter is readable on the PTY.
		# Bash read -t 0 polls without consuming it.
		coproc {
			SHELL=/bin/bash timeout 10s script -qefc '
				echo $$ > "$WORK/handoff-pid"
				tty > "$WORK/handoff-tty"
				until IFS= read -r -t 0; do sleep 0.01; done
				exec bash "$WORK/kexec-boot.sh" -b "$HANDOFF_BOOT" -e "$HANDOFF_ENTRY"
			' /dev/null
		}
		local runner=$COPROC_PID output=${COPROC[0]} input=${COPROC[1]} line
		printf '\n\n' >&"$input"
		while IFS= read -r line; do
			printf '%s\n' "$line"
			if [[ $line == *'Remove the USB boot drive'* ]]; then
				case $scenario in
				usb)
					if IFS= read -r -t 0 <"$(<"$WORK/handoff-tty")"; then
						printf 'early Enter still queued\n' >> "$TEST_EVENTS"
					fi
					# Withhold input briefly. The loader itself must still be
					# alive and must not have handed off on a queued Enter.
					command sleep 0.2
					if ! kill -0 "$(<"$WORK/handoff-pid")" 2>/dev/null ||
						grep -Fxq 'kexec -e' "$TEST_EVENTS"; then
						printf 'handoff before fresh Enter\n' >> "$TEST_EVENTS"
					else
						printf '\n' >&"$input"
					fi
					;;
				eof) printf '\004' >&"$input" ;;
				term) kill -TERM "$(<"$WORK/handoff-pid")" ;;
				esac
			fi
		done <&"$output" > "$WORK/console"
		wait "$runner" || rc=$?
	else
		HEADS_TTY=/dev/null bash "$WORK/kexec-boot.sh" -b "$HANDOFF_BOOT" -e "$HANDOFF_ENTRY" "${flags[@]}" > "$WORK/console" || rc=$?
	fi
	events_are "$expected"
	[[ $rc == "$expected_status" ]]
	if [[ $scenario == dry-run ]]; then
		grep -Fxq "$HANDOFF_BOOT/initrd.img" "$WORK/console"
	fi
	if [[ $scenario == usb || $scenario == eof || $scenario == term ]]; then
		grep -Fq 'Remove the USB boot drive' "$WORK/console"
	else
		! grep -Fq 'Remove the USB boot drive' "$WORK/console"
	fi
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
for test in test_optional_load_never_prompts test_seal_after_failed_discovery test_seal_after_toggle_with_partial_measurements test_save_after_failed_discovery test_seal_with_unavailable_usb test_seal_with_usb_ready test_seal_with_usb_disabled test_oem_fatal_signature_restores_ro test_oem_slice_boundaries test_defaults test_enabled_order test_measure_once test_measure_once_tpm2 test_module_pcr_override test_detect_target \
	test_mounted_boot_keeps_module_measurements test_mounted_boot_survives_usb_failure test_oem_discovery_loader_failure_skips_boot \
	test_oem_configured_loader_failure_is_fatal test_oem_configured_mount_lost_after_tree_check \
	test_oem_configured_mount_changed_before_save test_oem_configured_mount_changed_before_write \
	test_oem_configured_mount_changed_during_remount test_oem_unreadable_after_rw_restores_ro test_oem_refuses_wrong_pinned_mount \
	test_oem_refuses_write_protected_boot_before_signing \
	test_oem_configured_mount_replaced_while_writing test_oem_remount_retains_restrictions test_oem_configured_signing_with_stable_target \
	test_oem_configured_signing_rejects_bad_names test_oem_configured_bls_paths test_bls_path_prefix_component test_oem_early_signed_usb test_oem_early_unsigned_usb test_oem_early_blank_configured_usb_skips_other_disks \
	test_oem_early_unreadable_directory test_oem_rejects_changed_boot_before_signing \
	test_oem_early_foreign_mount test_oem_early_missing_usb test_oem_early_failed_usb_mount test_oem_early_loader_error \
	test_oem_early_mounted_alias test_oem_early_report_already_shown test_oem_early_no_device test_oem_early_disabled \
	test_late_configured_device test_disconnected_configured_device test_usb_option_off_skips_target_wait test_immediate_configured_device \
	test_late_fallback_after_unbootable_partition test_fallback_at_last_poll test_unavailable_fallback_shares_wait_limit \
	test_unconfigured_late_usb_boot test_unconfigured_usb_at_scan test_unconfigured_usb_timeout \
	test_usb_only_at_scan test_usb_only_after_configured_timeout test_transient_fdisk_device_listed_by_alias \
	test_transient_usb_mount_at_initial_scan test_transient_usb_mount_after_initial_scan test_transient_mount_of_configured_device \
	test_transient_configured_device_also_in_usb_scan test_unmountable_usb_stops_after_last_poll test_disabled_usb_does_not_retry_mount \
	test_usb_size_query_recovers test_usb_zero_size_recovers test_usb_known_small_volume_skipped_once \
	test_configured_usb_precedes_ready_internal_disk test_internal_boot_after_configured_usb_timeout \
	test_normal_boot_finds_internal_disk_after_usb_failure \
	test_detect_default test_detect_missing test_detect_load_failure test_signing_requires_detected_boot test_controller_failure \
	test_selector test_selector_default test_selector_failure test_generic test_generic_mount_after_usb_failure test_generic_late_configured_device test_generic_usb_disabled \
	test_toggle_cancel test_toggle_on_off test_toggle_persistence test_pcr5_policy; do
	reset_fixture
	# An independent shell keeps set -e effective inside the test. Running a
	# test function as an if-condition would suppress errexit in all its callees.
	export -f "$test" test_seal_preflight checked_slice test_measure_once configured_device_case late_fallback_case assert_one_second_polls events_are no_secret_operations load_functions oem_inspection_case oem_target_case
	if bash -e -o pipefail -c "$test" > "$WORK/result" 2>&1; then
		printf 'PASS %s\n' "$test"
		PASS=$((PASS + 1))
	else
		printf 'FAIL %s\n' "$test"
		cat "$WORK/result"
		FAIL=$((FAIL + 1))
	fi
done
export -f test_usb_removal_pause events_are
loaded=$'kexec -l\ntpm kexec_finalize\n'
for scenario in usb internal disabled storage-off non-xen dry-run unknown load-failed unmount-failed eof term; do
	reset_fixture
	expected_status=0
	case $scenario in
	usb) expected="$loaded"$'umount\nkexec -e\n' ;;
	internal|disabled|storage-off|non-xen) expected="$loaded"$'kexec -e\n' ;;
	dry-run) expected='' ;;
	unknown) expected=$'fatal\n'; expected_status=71 ;;
	load-failed) expected=$'kexec -l\nfatal\n'; expected_status=71 ;;
	term) expected="$loaded"$'umount\nkexec -u\n'; expected_status=143 ;;
	unmount-failed|eof) expected="$loaded"$'umount\nkexec -u\nfatal\n'; expected_status=71 ;;
	esac
	if bash -e -o pipefail -c 'test_usb_removal_pause "$@"' _ "$scenario" "$expected" "$expected_status" > "$WORK/result" 2>&1; then
		printf 'PASS removal pause: %s\n' "$scenario"
		PASS=$((PASS + 1))
	else
		printf 'FAIL removal pause: %s\n' "$scenario"
		cat "$WORK/result"
		FAIL=$((FAIL + 1))
	fi
done
printf '\n%d passed; %d failed\n' "$PASS" "$FAIL"
[[ $FAIL == 0 ]]
