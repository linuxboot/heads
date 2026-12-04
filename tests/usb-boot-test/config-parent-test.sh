#!/bin/bash
# Exercise config-gui as a child of the real main GUI, without hardware access.
set -e -o pipefail

REPO=${HEADS_SOURCE_ROOT:-$(cd "$(dirname "$0")/../.." && pwd)}
WORK=$(mktemp -d "${TMPDIR:-/tmp}/heads-config-parent-test.XXXXXXXX")
trap 'rm -rf -- "$WORK"' EXIT
export WORK
export TEST_FS="$WORK/root"
export TEST_EVENTS="$WORK/events"
mkdir -p "$TEST_FS"/{etc,tmp,boot,dev,proc,sys,lib/modules,bin} "$WORK/bin"

fixture_copy() {
	sed -E "s#/(etc|tmp|boot|dev|proc|sys|lib|bin)/#$TEST_FS/\1/#g; s#/boot([\" \t;]|$)#$TEST_FS/boot\1#g" "$1" > "$2"
}
fixture_copy "$REPO/initrd/etc/functions.sh" "$TEST_FS/etc/functions.sh"
fixture_copy "$REPO/initrd/bin/gui-init.sh" "$WORK/gui-init.sh"
fixture_copy "$REPO/initrd/bin/config-gui.sh" "$WORK/config-gui.sh"

cat > "$WORK/stubs.sh" <<'STUBS'
TRACE_FUNC() { :; }
DEBUG() { :; }
detect_heads_tty() { :; }
whiptail() { return "${TEST_CANCEL:-0}"; }
whiptail_warning() { whiptail "$@"; }
whiptail_type() {
	case " $* " in
	*' --menu '*)
		case " $* " in
		*'Config Management Menu'*) printf 'x\n' >&2;;
		*) printf 'c\n' >&2;;
		esac
		;;
	esac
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
bash "$WORK/config-gui.sh" S || exit $?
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
	export _HEADS_TEST=y TEST_CHILD_STATUS="$child_status" TEST_CANCEL="$cancel"
	# The upstream test guard loads all GUI functions without entering boot.
	. "$WORK/gui-init.sh"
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

test_enable() { run_case n y 0 0; }
test_disable() { run_case y n 0 0; }
test_child_failure_after_change() { run_case y n 23 0; }
test_child_failure_without_change() { run_case y y 23 1; }

PASS=0
FAIL=0
for test in test_enable test_disable test_child_failure_after_change test_child_failure_without_change; do
	export -f "$test" run_case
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
[[ "$FAIL" == 0 ]]
