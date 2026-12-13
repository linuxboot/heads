#!/usr/bin/env python3
"""Exercise the shipped maintenance CLI with dummy files, mounts and headers.

Only the common.sh import, /boot cwd and lock pathname are redirected in
the CLI fixture. Real flock, SHA-256, cat, cmp and rename operate inside a
TemporaryDirectory. Mount tests use tmpfs only inside an isolated user/mount
namespace. No host mount, block device, dracut or updater is used.
"""
from contextlib import contextmanager, nullcontext
from pathlib import Path
import errno
import fcntl
import hashlib
import importlib.util
import json
import os
import selectors
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

if __package__:
    from .fork_fixture import SubreaperTestCase, child_exited, optional_pidfd, owned_session, wait_for_worker, watch_process
else:
    from fork_fixture import SubreaperTestCase, child_exited, optional_pidfd, owned_session, wait_for_worker, watch_process

BASE = Path(__file__).resolve().parents[1]
CLI_SOURCE = (BASE / 'datashur/datashur-maint').read_text()
COMMON_SOURCE = (BASE / 'datashur/common.sh').read_text()
MODULE_SOURCE = (BASE / 'datashur/module-setup.sh').read_text()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def stop_fixture(proc):
    if proc.returncode is not None:
        return
    # All callers keep the leader waitable until this final group signal.
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT})
    try:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=5)
        # The worker is a subreaper. Wait for the rest of this group to
        # release its descriptors (including flock) before returning.
        deadline = time.monotonic() + 5
        while True:
            try:
                waited, _ = os.waitpid(-proc.pid, os.WNOHANG)
            except ChildProcessError:
                break
            if time.monotonic() >= deadline:
                raise TimeoutError('fixture descendants did not exit after SIGKILL')
            if not waited:
                time.sleep(.01)
    finally:
        proc.stdout.close()
        proc.stderr.close()
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def finish_fixture(proc, *, timeout):
    deadline = time.monotonic() + timeout
    buffers = {proc.stdout: bytearray(), proc.stderr: bytearray()}
    try:
        # Wait for both EOFs and leader exit without reaping the leader.
        # communicate() can reap it while handling a KeyboardInterrupt.
        with optional_pidfd(proc.pid) as leader, selectors.PollSelector() as poll:
            for stream in buffers:
                poll.register(stream, selectors.EVENT_READ)
            if leader is not None:
                poll.register(leader, selectors.EVENT_READ)
            while poll.get_map() or (leader is None and not child_exited(proc.pid)):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(proc.args, timeout)
                # After both EOFs, a host without pidfds can only poll waitid.
                if not poll.get_map():
                    remaining = min(.025, remaining)
                for key, _ in poll.select(remaining):
                    stream = key.fileobj
                    if stream in buffers:
                        chunk = os.read(key.fd, 65536)
                        if chunk:
                            buffers[stream].extend(chunk)
                            continue
                    poll.unregister(stream)
        return tuple(buffers[stream].decode(stream.encoding) for stream in buffers)
    finally:
        stop_fixture(proc)


def fixture_process(command, *, env):
    return owned_session(command, stop_fixture, env=env, text=True,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def run_fixture_command(command, *, timeout, env=None):
    with fixture_process(command, env=env) as proc:
        stdout, stderr = finish_fixture(proc, timeout=timeout)
    return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)


class ReviewFixTests(SubreaperTestCase):
    def set_up_subreaper(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="datashur user's test-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ram = self.root / 'ram'
        self.boot = self.root / 'boot'
        self.ram.mkdir()
        (self.ram / 'tmp').mkdir(mode=0o700)
        self.boot.mkdir(mode=0o755)
        self.lock = self.root / 'datashur-maint.lock'
        self.image = self.ram / 'prova-test.img'
        self.record = self.ram / 'verified-test.sha256'
        self.report = self.ram / 'exitrd-checked-test.json'
        self.active = self.boot / 'initramfs-test.img'
        self.image.write_bytes(b'NEW VERIFIED IMAGE\n')
        self.image.chmod(0o600)
        self.active.write_bytes(b'ORIGINAL ACTIVE IMAGE\n')
        self.record.write_text(f'{digest(self.image.read_bytes())}  {self.image}\n')
        self.report.write_text(json.dumps(self.report_fields(), indent=2, sort_keys=True) + '\n')
        self.report.chmod(0o600)
        (self.ram / 'header.img').write_text('DUMMY HEADER\n')
        self.env = {'PATH': os.environ.get('PATH', os.defpath), 'LC_ALL': 'C'}
        self.env.update(TEST_ROOT=str(self.root), TEST_MODE='normal', TEST_EXITRD_MODULE='yes')
        fd = os.open(self.boot, os.O_RDONLY | os.O_DIRECTORY)
        try:
            mount_id = next(line.split()[1] for line in
                            Path(f'/proc/self/fdinfo/{fd}').read_text().splitlines()
                            if line.startswith('mnt_id:'))
        finally:
            os.close(fd)
        self.env['TEST_MOUNT_ID'] = mount_id
        common = self.root / 'common.sh'
        # Keep the fixture path in the environment. The case pattern is already
        # double-quoted in common.sh, while the other BOOT arguments are bare.
        source = COMMON_SOURCE.replace('"/boot/', '"$TEST_ROOT/boot/')
        source = source.replace(' /boot', ' "$TEST_ROOT/boot"')
        common.write_text(source.replace('/run/datashur-maint.lock', shlex.quote(str(self.lock))) + '\n' + r'''
DS_RAM="${TEST_RAM:-$TEST_ROOT/ram}"
DS_BOOT_UUID=fixture-usb
ds_error() { printf 'DATASHUR: %s\n' "$*" >&2; return 1; }
ds_host() { return 0; }
ds_swap() { return 0; }
ds_ram() { return 0; }
ds_crypttab() { return 0; }
ds_kernel() { return 0; }
ds_fresh_header() {
    if [[ ${RECORD_HEADER_GUARD:-n} == y ]]; then : > "$TEST_ROOT/header-read"; fi
    if [[ $TEST_MODE == pause_module_guard ]]; then
        : > "$TEST_ROOT/entered"
        while [[ ! -e $TEST_ROOT/release ]]; do sleep 0.02; done
    fi
    return 0
}
ds_header_device() {
    [[ $TEST_MODE == prepare_copy ]] && return 0
    printf 'unexpected header access\n' >&2; return 99
}
findmnt() {
    if [[ $TEST_MODE == bind_root ]]; then
        # The namespace supplies real mount IDs and filesystem roots; only
        # the UUID, ext4 type and writable flag represent the production USB.
        if [[ $* == *'ID,UUID,FSTYPE,OPTIONS,FSROOT' ]]; then
            command findmnt -rn -o ID,MAJ:MIN,FSROOT |
                awk -v device="$TEST_USB_DEV" '$2 == device {print $1, "fixture-usb ext4 rw", $3}'
            return
        elif [[ $* == *' -o UUID,FSTYPE,OPTIONS,FSROOT' ]]; then
            command findmnt -rn -M "$TEST_ROOT/boot" -o MAJ:MIN,FSROOT |
                awk -v device="$TEST_USB_DEV" '{print ($1 == device ? "fixture-usb" : "other"), "ext4 rw", $2}'
            return
        elif [[ $* == *' -o TARGET,FSTYPE,OPTIONS' ]]; then
            # Unprivileged tmpfs cannot set noswap; model it on the lower
            # mount only and preserve all the records returned by the kernel.
            command findmnt "$@" | awk 'NR == 1 {$3 = $3 ",noswap"} {print}'
            return
        fi
    elif [[ $TEST_MODE == trial_mount && $* == *' -o TARGET' ]]; then
        command findmnt "$@"
        return
    fi
    if [[ $* == *' -o UUID,FSTYPE,OPTIONS,FSROOT' ]]; then
        printf 'fixture-usb ext4 rw /\n'
    elif [[ $* == '-nr -T /run -o FSTYPE' ]]; then printf 'tmpfs\n'
    elif [[ $* == *'ID,UUID,FSTYPE,OPTIONS'* ]]; then
        if [[ $TEST_MODE == wrong_pinned_mount ]]; then
            printf '%s root-filesystem ext4 rw /\n' "$TEST_MOUNT_ID"
        else
            printf '%s fixture-usb ext4 rw /\n' "$TEST_MOUNT_ID"
        fi
    else printf '%s\n' "$DS_RAM"; fi
}
mountpoint() { [[ ${!#} == "$DS_RAM" ]] || command mountpoint "$@"; }
cd() {
    command cd "$@" || return
    if [[ $TEST_MODE == overmount_after_cd ]]; then
        mount -t tmpfs none "$TEST_ROOT/boot"
        export TEST_MOUNT_ID=$(command findmnt -rn -M "$TEST_ROOT/boot" -o ID)
        printf 'UNCHANGED USB IMAGE\n' > "$TEST_ROOT/boot/initramfs-test.img"
    fi
}
cp() {
    if [[ $TEST_MODE == pause_module_copy ]]; then
        : > "$TEST_ROOT/entered"
        while [[ ! -e $TEST_ROOT/release ]]; do sleep 0.02; done
    fi
    command cp "$@"
}
cat() {
    if [[ ${1:-} == "$DS_RAM/prova-test.img" ]]; then : > "$TEST_ROOT/copy-entered"; fi
    if [[ $TEST_MODE == fail_copy ]]; then printf 'PARTIAL COPY\n'; return 23; fi
    if [[ $TEST_MODE == pause_copy ]]; then
        printf 'PARTIAL COPY\n'
        : > "$TEST_ROOT/entered"
        while [[ ! -e $TEST_ROOT/release ]]; do sleep 0.02; done
    fi
    command cat "$@"
}
mv() {
    command mv "$@" || return
    if [[ $TEST_MODE == cancel_after_rename ]]; then kill -TERM "$$"; fi
}
mktemp() {
    if [[ ${1:-} == .datashur-* ]]; then : > "$TEST_ROOT/staging-entered"; fi
    local created
    created=$(command mktemp "$@") || return
    if [[ $TEST_MODE == cancel_during_mktemp ]]; then kill -TERM "$$"; fi
    if [[ $TEST_MODE == pause_mktemp_before_output ]]; then
        : > "$TEST_ROOT/entered"
        while [[ ! -e $TEST_ROOT/release ]]; do sleep 0.02; done
    fi
    printf '%s\n' "$created"
}
ds_image_crypttab() { printf 'DUMMY CRYPTTAB\n'; }
lsinitrd() {
    if [[ $1 == -f && $2 == luks/header.img ]]; then
        case $TEST_MODE in
            pause_verify)
                : > "$TEST_ROOT/entered"
                while [[ ! -e $TEST_ROOT/release ]]; do sleep 0.02; done
                ;;
            replace_source)
                printf 'UNVERIFIED REPLACEMENT\n' > "$DS_RAM/prova-test.img"
                # A late rewrite of the record must not replace the captured hash.
                sha256sum "$DS_RAM/prova-test.img" > "$DS_RAM/verified-test.sha256"
                ;;
            fail_verify) return 19 ;;
        esac
        printf 'DUMMY HEADER\n'
    elif [[ $1 == -f && $2 == etc/crypttab ]]; then
        printf 'DUMMY CRYPTTAB\n'
    elif [[ $1 == -f && $2 == usr/lib/dracut/modules.txt ]]; then
        if [[ ${TEST_READ_MODULES_FROM_IMAGE:-} == yes ]]; then command cat "${!#}"; return; fi
        printf '%s\n' crypt systemd-cryptsetup i18n qubes-pciback datashur-maint
        if [[ ${TEST_EXITRD_MODULE:-} == yes ]]; then printf '%s\n' v56-exitrd; fi
    else
        return 98
    fi
}
dracut() {
    : > "$TEST_ROOT/dracut-called"
    if [[ $TEST_MODE == prepared_fixture ]]; then
        return 0  # Candidate bytes already supplied by this test.
    fi
    if [[ $TEST_MODE == overwrite_candidate ]]; then
        printf 'UNVERIFIED DRACUT IMAGE\n' > "$DS_RAM/prova-test.img"
        return 0
    fi
    if [[ $TEST_MODE == module_build ]]; then
        local arg force=
        for arg; do
            [[ $arg != --force && $arg != -f ]] || force=yes
        done
        export force
        bash -p "$TEST_ROOT/run-module"
        return
    fi
    : > "$TEST_ROOT/entered"
    while [[ ! -e $TEST_ROOT/release ]]; do sleep 0.02; done
    return 17
}
sync() {
    if [[ $TEST_MODE == fail_final_sync && $* == '-f .' ]]; then return 24; fi
    return 0
}
umount() {
    [[ $1 == "$DS_RAM" ]] || return 97
    printf 'umount\n' >> "$TEST_ROOT/events"
    # A plain temporary directory stands in for the separate mounted tmpfs.
    command rm -rf -- "$DS_RAM"/*
}
''')
        source = CLI_SOURCE
        for old, new in [
            ('. /usr/local/lib/datashur-maint/common.sh', '. ' + shlex.quote(str(common))),
            ('ds_lock=/run/datashur-maint.lock', 'ds_lock=' + shlex.quote(str(self.lock))),
            ('        cd /boot\n', '        cd ' + shlex.quote(str(self.boot)) + '\n'),
        ]:
            self.assertEqual(source.count(old), 1)
            source = source.replace(old, new)
        self.script = self.root / 'datashur-maint'
        self.script.write_text(source)
        self.module = self.root / 'module-setup.sh'
        module = MODULE_SOURCE.replace('. /usr/local/lib/datashur-maint/common.sh',
                                       '. ' + shlex.quote(str(common)))
        # The lock path itself stays fixed in production; only the inert fixture redirects it.
        module = module.replace('/run/datashur-maint.lock', shlex.quote(str(self.lock)))
        self.module.write_text(module)
        self.runner = self.root / 'run-module'
        self.runner.write_text('set -euo pipefail\n'
                               'kernel=test\n'
                               'DRACUT_TMPDIR="$TEST_ROOT/ram/tmp/dracut.fixture"\n'
                               'initdir="$DRACUT_TMPDIR/init"\n'
                               'outfile="$TEST_ROOT/ram/prova-test.img"\n'
                               'install_items=()\n'
                               'mkdir -p "$initdir"\n'
                               'inst_dir() { mkdir -p "$initdir$1"; }\n'
                               '. ' + shlex.quote(str(self.module)) + '\ninstall\n')
        self.device = self.root / 'inert-header-device'
        self.device.write_text('REPLACEMENT HEADER\n')

    def report_fields(self):
        return dict(schema=1, status='verified', verification='static-only', kernel='test',
                    image_sha256=digest(self.image.read_bytes()), payload_sha256=digest(b'payload'),
                    payload_entries=1)

    def run_cli(self, *args, mode='normal'):
        return run_fixture_command(['bash', str(self.script), *args], timeout=10,
                                   env=self.env | {'TEST_MODE': mode})

    def test_one_shot_timeout_stops_descendant_retaining_output(self):
        self.check_pipe_holder_cleanup(interrupt=False)

    def test_ctrl_c_at_spawn_reaps_the_new_session(self):
        spawned = []
        popen = subprocess.Popen
        def interrupt_after_spawn(*args, **kwargs):
            spawned.append(popen(*args, **kwargs))
            signal.raise_signal(signal.SIGINT)
            return spawned[-1]
        try:
            with mock.patch.object(subprocess, 'Popen', side_effect=interrupt_after_spawn), \
                    self.assertRaises(KeyboardInterrupt):
                run_fixture_command(['sleep', '30'], timeout=5)
            self.assertIsNotNone(spawned[0].returncode, 'orphaned fixture after spawn')
        finally:
            if spawned and spawned[0].returncode is None:
                stop_fixture(spawned[0])

    def test_interrupt_at_teardown_waits_for_reap_and_preserves_the_first_interrupt(self):
        stop = stop_fixture
        for outcome in ('success', 'failure', 'interrupt'):
            with self.subTest(outcome=outcome):
                signals = []
                first = KeyboardInterrupt('first Ctrl-C')

                def interrupt(signum, frame):
                    signals.append(proc.returncode)
                    if len(signals) == 1:
                        raise first
                    raise KeyboardInterrupt('repeated Ctrl-C')

                def interrupt_before_stop(proc):
                    signal.raise_signal(signal.SIGINT)
                    stop(proc)

                previous = signal.signal(signal.SIGINT, interrupt)
                proc = None
                try:
                    with mock.patch(__name__ + '.stop_fixture', side_effect=interrupt_before_stop), \
                            self.assertRaises(KeyboardInterrupt) as caught:
                        with fixture_process(['sleep', '30'], env=self.env) as proc:
                            if outcome == 'interrupt':
                                signal.raise_signal(signal.SIGINT)
                            if outcome == 'failure':
                                self.fail('fixture readiness timeout')
                    self.assertIs(caught.exception, first)
                    self.assertEqual(proc.returncode, -signal.SIGKILL)
                    self.assertEqual(signals, [None if outcome == 'interrupt' else -signal.SIGKILL])
                    if outcome == 'failure':
                        self.assertIsInstance(first.__context__, AssertionError)
                        self.assertEqual(str(first.__context__), 'fixture readiness timeout')
                finally:
                    signal.signal(signal.SIGINT, previous)
                    if proc is not None and proc.returncode is None:
                        stop(proc)

    def test_ctrl_c_during_paused_activation_releases_the_lock(self):
        with self.assertRaises(KeyboardInterrupt):
            with self.start_paused('activate', 'test', mode='pause_verify'):
                signal.raise_signal(signal.SIGINT)
        self.assert_lock_available()

    def hold_activation_for_parent(self):
        # Called explicitly by the runner-death test, never by discovery.
        with self.start_paused('activate', 'test', mode='pause_verify') as proc:
            marker = Path(os.environ['FIXTURE_READY'])
            temporary = marker.with_suffix('.tmp')
            temporary.write_text(json.dumps([proc.pid, str(self.lock)]))
            temporary.rename(marker)
            time.sleep(20)
            self.fail('expected the parent to terminate the runner')

    def test_sigint_stops_descendant_even_when_shell_has_already_exited(self):
        self.check_pipe_holder_cleanup(interrupt=True)

    def check_pipe_holder_cleanup(self, *, interrupt):
        marker = self.root / 'sleeper'
        self.script.write_text('sleep 30 &\nprintf "%s" "$!" > "$TEST_ROOT/pid.tmp"\n'
                               'mv "$TEST_ROOT/pid.tmp" "$TEST_ROOT/sleeper"\n')
        with fixture_process(['bash', str(self.script)], env=self.env) as proc:
            deadline = time.monotonic() + 5
            while not child_exited(proc.pid):
                if time.monotonic() >= deadline:
                    self.fail('shell did not exit before cancellation')
                time.sleep(.01)
            with watch_process(int(marker.read_text())) as holder_exited:
                if interrupt:
                    # The actual SIGINT arrives during pipe capture, with the
                    # leader already waitable and the child holding both pipes.
                    with mock.patch.object(selectors.PollSelector, 'select',
                                           side_effect=lambda *a: signal.raise_signal(signal.SIGINT)), \
                            self.assertRaises(KeyboardInterrupt):
                        finish_fixture(proc, timeout=5)
                else:
                    with self.assertRaises(subprocess.TimeoutExpired):
                        finish_fixture(proc, timeout=.05)
                self.assertTrue(holder_exited(1), 'cancellation left the pipe holder running')

    def start_paused(self, *args, mode):
        return self.start_paused_command(['bash', str(self.script), *args], mode)

    @contextmanager
    def start_paused_command(self, command, mode):
        with fixture_process(command, env=self.env | {'TEST_MODE': mode}) as proc:
            deadline = time.monotonic() + 5
            while not (self.root / 'entered').exists():
                if os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is not None:
                    # Reserve the leader's PID until the group can no longer keep
                    # stdout/stderr open through a surviving descendant.
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    self.fail(f'Process exited before pause: {finish_fixture(proc, timeout=5)}')
                if time.monotonic() > deadline:
                    self.fail('Timed out waiting for fixture pause')
                time.sleep(0.02)
            yield proc

    def test_early_fixture_exit_stops_descendant_holding_diagnostic_pipe(self):
        cmd = ['bash', '-c', '''
            (
                deadline=$((SECONDS + 30))
                while [[ ! -e $TEST_ROOT/release && $SECONDS -lt $deadline ]]; do sleep .05; done
                echo PIPE_HOLDER_FINISHED
            ) &
            echo EARLY_EXIT
            exit 23
        ''']
        with self.assertRaisesRegex(AssertionError, 'Process exited before pause:') as failure:
            with self.start_paused_command(cmd, 'normal'):
                self.fail('fixture unexpectedly paused')
        self.assertIn('EARLY_EXIT', str(failure.exception))
        self.assertNotIn('PIPE_HOLDER_FINISHED', str(failure.exception))

    def workspace_snapshot(self):
        return {str(p.relative_to(self.root)): p.read_bytes()
                for base in [self.ram, self.boot] for p in base.rglob('*')
                if p.is_file()}

    def assert_lock_available(self):
        result = subprocess.run(['flock', '-n', str(self.lock), 'true'],
                                capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_success_installs_verified_bytes_and_releases_lock(self):
        expected = self.image.read_bytes()
        result = self.run_cli('activate', 'test')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('IMAGE_ACTIVE_ON_USB', result.stdout)
        self.assertTrue((self.root / 'copy-entered').exists())
        self.assertTrue((self.root / 'staging-entered').exists())
        self.assertEqual(self.active.read_bytes(), expected)
        self.assertEqual(self.active.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(self.boot.glob('.datashur-*')), [])
        self.assert_lock_available()

    def test_all_other_operations_refused_during_activation(self):
        with self.start_paused('activate', 'test', mode='pause_verify') as proc:
            before = self.workspace_snapshot()
            for args in [('candidate', 'test'), ('candidate', 'different-kernel'),
                         ('activate', 'test'), ('prepare', '/dev/fake-test-only'),
                         ('finish',)]:
                with self.subTest(args=args):
                    result = self.run_cli(*args)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn('Another datashur-maint operation', result.stderr)
                    self.assertEqual(self.workspace_snapshot(), before)
            (self.root / 'release').touch()
            stdout, stderr = finish_fixture(proc, timeout=5)
        self.assertEqual(proc.returncode, 0, stderr)
        self.assertIn('IMAGE_ACTIVE_ON_USB', stdout)

    def test_build_holds_lock_until_dracut_finishes(self):
        with self.start_paused('candidate', 'test', mode='normal') as proc:
            self.assertTrue((self.root / 'dracut-called').exists())
            for args in [('activate', 'test'), ('finish',)]:
                result = self.run_cli(*args)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('Another datashur-maint operation', result.stderr)
            (self.root / 'release').touch()
            finish_fixture(proc, timeout=5)
        self.assertNotEqual(proc.returncode, 0)  # Mock dracut fails deliberately.
        self.assertFalse(self.record.exists())
        self.assert_lock_available()

    def test_replaced_source_and_record_cannot_change_active_image(self):
        before = self.active.read_bytes()
        result = self.run_cli('activate', 'test', mode='replace_source')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('IMAGE_ACTIVE_ON_USB', result.stdout)
        self.assertEqual(self.active.read_bytes(), before)
        self.assertEqual(list(self.boot.glob('.datashur-*')), [])
        self.assert_lock_available()


    def test_failed_copy_removes_only_unpublished_file_and_allows_retry(self):
        before = self.active.read_bytes()
        result = self.run_cli('activate', 'test', mode='fail_copy')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.active.read_bytes(), before)
        self.assertEqual(list(self.boot.glob('.datashur-*')), [])
        retried = self.run_cli('activate', 'test')
        self.assertEqual(retried.returncode, 0, retried.stderr)
        self.assertEqual(self.active.read_bytes(), self.image.read_bytes())

    def test_final_sync_failure_reports_completed_replacement(self):
        expected = self.image.read_bytes()
        result = self.run_cli('activate', 'test', mode='fail_final_sync')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.active.read_bytes(), expected)
        self.assertEqual(list(self.boot.glob('.datashur-*')), [])
        self.assertIn('replaced', result.stderr)
        self.assertIn('durability', result.stderr)
        self.assertNotIn('copy interrupted', result.stderr)
        self.assertNotIn('IMAGE_ACTIVE_ON_USB', result.stdout)
        self.assert_lock_available()

    def test_activation_rejects_wrong_pinned_mount_before_copy(self):
        before = self.active.read_bytes()
        result = self.run_cli('activate', 'test', mode='wrong_pinned_mount')
        self.assertIn('The opened BOOT directory is not on the expected writable datAshur filesystem.',
                      result.stderr)
        self.assertFalse((self.root / 'copy-entered').exists())
        self.assertFalse((self.root / 'staging-entered').exists())
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.active.read_bytes(), before)
        self.assertEqual(list(self.boot.glob('.datashur-*')), [])

    def test_candidate_preserves_receipt_and_output_if_existing_image_is_not_private(self):
        before = self.image.read_bytes()
        receipt = self.record.read_bytes()
        for case in ('readable', 'linked'):
            with self.subTest(case=case):
                self.image.chmod(0o644 if case == 'readable' else 0o600)
                if case == 'linked':
                    os.link(self.image, self.ram / 'second-name')
                result = self.run_cli('candidate', 'test', mode='overwrite_candidate')
                self.assertNotEqual(result.returncode, 0, result.stdout)
                self.assertIn('private', result.stderr.lower())
                self.assertFalse((self.root / 'dracut-called').exists())
                self.assertEqual(self.image.read_bytes(), before)
                self.assertEqual(self.record.read_bytes(), receipt)

    def test_candidate_rejects_symlink_before_dracut_can_write(self):
        self.image.unlink()
        self.image.symlink_to(self.active)
        before = self.active.read_bytes()
        result = self.run_cli('candidate', 'test', mode='overwrite_candidate')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.active.read_bytes(), before)
        self.assertFalse((self.root / 'dracut-called').exists())

    def assert_exitrd_activation_refused(self):
        before = self.active.read_bytes()
        result = self.run_cli('activate', 'test')
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('exitrd', result.stderr.lower())
        self.assertNotIn('IMAGE_ACTIVE_ON_USB', result.stdout)
        self.assertFalse((self.root / 'staging-entered').exists())
        self.assertFalse((self.root / 'copy-entered').exists())
        self.assertEqual(self.active.read_bytes(), before)
        return result.stderr

    def test_rebuild_requires_new_exitrd_report_before_usb_activation(self):
        spec = importlib.util.spec_from_file_location('exitrd_trial', BASE / 'integrate.py')
        trial = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(trial)
        report = self.report
        report.unlink()
        with mock.patch.object(trial, 'trusted_parents'), \
                mock.patch.object(trial, 'trusted_bytes', side_effect=Path.read_bytes):
            trial.publish_report(report, self.report_fields())
            first = report.read_bytes()
            rebuilt = self.run_cli('candidate', 'test', mode='overwrite_candidate')
            self.assertEqual(rebuilt.returncode, 0, rebuilt.stderr)
            self.assertNotEqual(json.loads(first)['image_sha256'], digest(self.image.read_bytes()))
            self.assertIn('from the delivery directory: python3 -I ./exitrd-r6.py verify test',
                          self.assert_exitrd_activation_refused())
            self.assertEqual(report.read_bytes(), first)
            trial.publish_report(report, self.report_fields())
        active = self.run_cli('activate', 'test')
        self.assertEqual(active.returncode, 0, active.stderr)
        self.assertEqual(self.active.read_bytes(), self.image.read_bytes())

    def test_module_requires_matching_report_before_publication(self):
        self.report.unlink()
        self.assertIn('from the delivery directory: python3 -I ./exitrd-r6.py verify test',
                      self.assert_exitrd_activation_refused())

    def test_missing_module_stops_activation_even_with_matching_receipts(self):
        self.env['TEST_EXITRD_MODULE'] = 'no'
        verifier = self.redirect_header_inventory_checker()
        # The mocked reader supplies the module list; keep the dummy newc
        # prefix away from any real host skipcpio.
        self.script.write_text(self.script.read_text().replace('/usr/lib/dracut/skipcpio',
                                                               '"$TEST_ROOT/missing-skipcpio"'))
        # Either historical format could obtain a maintenance receipt without
        # a full inventory. Both must fail before staging, even with a report.
        for prefix in (b'070701', bytes.fromhex('1f8b')):
            self.image.write_bytes(prefix + b' inert image')
            self.record.write_text(f'{digest(self.image.read_bytes())}  {self.image}\n')
            for reported in (False, True):
                with self.subTest(prefix=prefix, reported=reported):
                    if reported:
                        self.report.write_text(json.dumps(self.report_fields(), indent=2,
                                                         sort_keys=True) + '\n')
                    else:
                        self.report.unlink(missing_ok=True)
                    reason = self.assert_exitrd_activation_refused()
                    self.assertIn('missing the v56-exitrd module', reason)
                    self.assertIn('from the delivery directory: python3 -I ./exitrd-r6.py verify test', reason)
        # The optional diagnostic scanner for candidates must not run here.
        calls = self.root / 'unexpected-check'
        verifier.write_text(f'from pathlib import Path\nPath({str(calls)!r}).touch()\n')
        verifier.chmod(0o644)
        self.assertIn('missing the v56-exitrd module', self.assert_exitrd_activation_refused())
        self.assertFalse(calls.exists())

    def test_activation_checks_image_regardless_of_system_dracut_setting(self):
        self.env['TEST_EXITRD_MODULE'] = 'no'
        self.env['TEST_AUTO_CONFIG'] = str(BASE / 'exitrd/98-v56-exitrd.conf')
        self.run_mount_namespace(r'''
mount -t tmpfs -o size=1M tmpfs /etc
mkdir /etc/dracut.conf.d
for configured in no yes; do
    if [[ $configured == yes ]]; then
        cp "$TEST_AUTO_CONFIG" /etc/dracut.conf.d/98-v56-exitrd.conf
    fi
    if bash "$TEST_ROOT/datashur-maint" activate test 2>"$TEST_ROOT/rejected"; then exit 1; fi
    grep -Fq 'missing the v56-exitrd module' "$TEST_ROOT/rejected"
    [[ ! -e $TEST_ROOT/staging-entered ]]
done
printf 'ISOLATED_BOOT_MOUNT_OK\n'
''')

    def test_unrelated_or_unsafe_exitrd_report_cannot_enable_activation(self):
        report = self.ram / 'exitrd-checked-test.json'
        def refused_existing_report():
            reason = self.assert_exitrd_activation_refused()
            self.assertIn(str(report), reason)
            self.assertNotIn('exitrd-r6.py verify', reason)

        fields = dict(schema=1, status='verified', verification='static-only', kernel='other',
                      image_sha256=digest(self.image.read_bytes()), payload_sha256=digest(b'payload'),
                      payload_entries=1)
        canonical = (json.dumps(fields, indent=2, sort_keys=True) + '\n').encode()
        for content in [b'{}', canonical, b'truncated']:
            with self.subTest(content=content):
                report.write_bytes(content)
                report.chmod(0o600)
                refused_existing_report()
                self.assertEqual(report.read_bytes(), content)
        report.unlink()
        report.symlink_to(self.root / 'missing')
        refused_existing_report()
        report.unlink()
        os.mkfifo(report, 0o600)
        refused_existing_report()

    def check_activation_cancellation(self, sig):
        before = self.active.read_bytes()
        with self.start_paused('activate', 'test', mode='pause_copy') as proc:
            # send_signal() may reap an exited leader before cleanup can stop its group.
            os.kill(proc.pid, sig)
            stdout, stderr = finish_fixture(proc, timeout=5)
        self.assertEqual(list(self.boot.glob('.datashur-*')), [])
        self.assertEqual(proc.returncode, 128 + sig, stderr)
        self.assertEqual(self.active.read_bytes(), before)
        self.assertNotIn('IMAGE_ACTIVE_ON_USB', stdout)
        self.assert_lock_available()

    def test_activation_sigterm_removes_unpublished_copy(self):
        self.check_activation_cancellation(signal.SIGTERM)

    def test_activation_sigint_removes_unpublished_copy(self):
        self.check_activation_cancellation(signal.SIGINT)

    def test_activation_sighup_removes_unpublished_copy(self):
        self.check_activation_cancellation(signal.SIGHUP)

    def test_cancellation_after_rename_reports_unconfirmed_durability(self):
        result = self.run_cli('activate', 'test', mode='cancel_after_rename')
        self.assertEqual(result.returncode, 128 + signal.SIGTERM, result.stderr)
        self.assertEqual(self.active.read_bytes(), self.image.read_bytes())
        self.assertEqual(list(self.boot.glob('.datashur-*')), [])
        self.assertIn('replaced', result.stderr)
        self.assertIn('durability', result.stderr)
        self.assertNotIn('IMAGE_ACTIVE_ON_USB', result.stdout)

    def test_cancellation_during_mktemp_reclaims_created_file(self):
        before = self.active.read_bytes()
        result = self.run_cli('activate', 'test', mode='cancel_during_mktemp')
        self.assertEqual(list(self.boot.glob('.datashur-*')), [])
        self.assertEqual(result.returncode, 128 + signal.SIGTERM, result.stderr)
        self.assertEqual(self.active.read_bytes(), before)
        self.assertNotIn('IMAGE_ACTIVE_ON_USB', result.stdout)

    def test_group_cancellation_before_mktemp_output_reports_empty_artifact(self):
        before = self.active.read_bytes()
        with self.start_paused('activate', 'test', mode='pause_mktemp_before_output') as proc:
            created = list(self.boot.glob('.datashur-*'))
            self.assertEqual(len(created), 1)
            self.assertEqual(created[0].read_bytes(), b'')
            # Kill the shell and mktemp command substitution before its name can
            # reach ds_new. No image bytes have been copied at this boundary.
            os.killpg(proc.pid, signal.SIGTERM)
            stdout, stderr = finish_fixture(proc, timeout=5)
        self.assertEqual(proc.returncode, 128 + signal.SIGTERM, stderr)
        self.assertEqual(list(self.boot.glob('.datashur-*')), created)
        self.assertEqual(created[0].read_bytes(), b'')
        self.assertEqual(self.active.read_bytes(), before)
        self.assertIn('empty temporary file may remain', stderr)
        self.assertNotIn('temporary copy removed', stderr)
        self.assertNotIn('IMAGE_ACTIVE_ON_USB', stdout)
        self.assert_lock_available()
        retried = self.run_cli('activate', 'test')
        self.assertEqual(retried.returncode, 0, retried.stderr)
        self.assertEqual(self.active.read_bytes(), self.image.read_bytes())
        # An unknown artifact is never removed using a wildcard on the USB.
        self.assertEqual(list(self.boot.glob('.datashur-*')), created)

    def test_cli_and_direct_build_require_private_lock_before_reading_header(self):
        self.image.unlink()
        self.lock.touch(mode=0o644)
        self.lock.chmod(0o644)
        env = self.env | {'RECORD_HEADER_GUARD': 'y'}
        for command in (['bash', '-p', str(self.script), 'finish'], ['bash', '-p', str(self.runner)]):
            with self.subTest(command=command):
                result = subprocess.run(command, env=env, text=True, capture_output=True, timeout=5)
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertIn('reboot', result.stderr)
                self.assertEqual(stat.S_IMODE(self.lock.stat().st_mode), 0o644)
                self.assertTrue(self.ram.exists())
                self.assertFalse((self.root / 'header-read').exists())
        with self.lock.open('rb'):
            self.lock.chmod(0o600)
            result = subprocess.run(['bash', '-p', str(self.runner)], env=env, text=True, capture_output=True, timeout=5)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('private maintenance lock', result.stderr)
            self.assertFalse((self.root / 'header-read').exists())
        result = subprocess.run(['bash', '-p', str(self.runner)], env=env, text=True, capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.root / 'header-read').exists())

    def test_cli_exclusive_creator_coordinates_with_reader_and_nested_build(self):
        result = self.run_cli('activate', 'test')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.lock.read_bytes(), b'datashur-maint: created private v1\n')
        self.assertEqual(stat.S_IMODE(self.lock.stat().st_mode), 0o600)
        with self.lock.open('rb'):
            result = self.run_cli('candidate', 'test', mode='module_build')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('CANDIDATE_VERIFIED_IN_RAM', result.stdout)

    def test_direct_output_stays_on_opened_directory_after_path_replacement(self):
        self.active.chmod(0o600)
        self.env['force'] = 'yes'
        runner = self.runner.read_text().replace(
            'outfile="$TEST_ROOT/ram/prova-test.img"',
            'outfile="$TEST_ROOT/boot/initramfs-test.img"')
        runner += ('mv "$TEST_ROOT/boot" "$TEST_ROOT/pinned-boot"\n'
                   'mkdir "$TEST_ROOT/boot"\n'
                   'printf "DIRECT IMAGE\\n" > "$DRACUT_TMPDIR/initramfs.img"\n'
                   'cp --reflink=auto "$DRACUT_TMPDIR/initramfs.img" "$outfile"\n')
        self.runner.write_text(runner)
        result = subprocess.run(['bash', '-p', str(self.runner)], text=True,
                                capture_output=True, timeout=5, env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / 'pinned-boot/initramfs-test.img').read_bytes(),
                         b'DIRECT IMAGE\n')
        self.assertFalse((self.boot / 'initramfs-test.img').exists())

    def run_mount_namespace(self, script):
        namespace = ['unshare', '-Urnm', '--propagation', 'private']
        try:
            probe = run_fixture_command([*namespace, 'mount', '-t', 'tmpfs', '-o', 'size=1M',
                                         'tmpfs', str(self.boot)], timeout=5, env=self.env)
        except FileNotFoundError:
            self.skipTest('unshare is unavailable')
        if probe.returncode:
            self.skipTest('Isolated tmpfs mount unavailable: ' + probe.stderr.strip())
        result = run_fixture_command([*namespace, 'bash', '-euc', script],
                                     timeout=10, env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('ISOLATED_BOOT_MOUNT_OK', result.stdout)

    def use_fixed_ram_mount_path(self):
        # The real bind-mount checks parse findmnt's TARGET for the fixed
        # /run/datashur-maint path. Keep that fixture path free of escapes,
        # even when TMPDIR contains spaces. BOOT still lives under TMPDIR.
        ram = tempfile.TemporaryDirectory(prefix='datashur-test-ram-', dir='/tmp')
        self.addCleanup(ram.cleanup)
        self.env['TEST_RAM'] = ram.name

    def test_activation_checks_real_cwd_mount_after_overmount(self):
        # Enter the underlying directory, then mount the USB stand-in over it.
        # The mount-ID check must reject the cwd despite a valid pathname mount.
        self.run_mount_namespace(r'''
mount --make-rprivate /
if TEST_MODE=overmount_after_cd bash "$TEST_ROOT/datashur-maint" activate test 2>"$TEST_ROOT/rejected"; then
    printf 'activation unexpectedly accepted underlying directory\n' >&2; exit 1
fi
grep -Fq 'The opened BOOT directory is not on the expected writable datAshur filesystem.' "$TEST_ROOT/rejected"
[[ ! -e $TEST_ROOT/staging-entered && ! -e $TEST_ROOT/copy-entered ]]
[[ $(cat "$TEST_ROOT/boot/initramfs-test.img") == 'UNCHANGED USB IMAGE' ]]
umount "$TEST_ROOT/boot"
[[ $(cat "$TEST_ROOT/boot/initramfs-test.img") == 'ORIGINAL ACTIVE IMAGE' ]]
printf 'ISOLATED_BOOT_MOUNT_OK\n'
''')

    def test_activation_checks_fsroot_of_real_bind_mounts(self):
        self.run_mount_namespace(r'''
mount --make-rprivate /
device="$TEST_ROOT/device"
mkdir "$device"
mount -t tmpfs -o mode=755 none "$device"
mkdir "$device/subdir"
printf 'ROOT IMAGE' > "$device/initramfs-test.img"
printf 'SUBDIR IMAGE' > "$device/subdir/initramfs-test.img"
export TEST_MODE=bind_root
export TEST_USB_DEV=$(findmnt -rn -M "$device" -o MAJ:MIN)
mount --bind "$device/subdir" "$TEST_ROOT/boot"
if bash "$TEST_ROOT/datashur-maint" activate test; then exit 1; fi
# Exercise the fd check independently of the earlier pathname check.
. "$TEST_ROOT/common.sh"
exec 8<"$TEST_ROOT/boot"
if ds_boot_fd 8; then exit 1; fi
exec 8<&-
[[ ! -e $TEST_ROOT/copy-entered && ! -e $TEST_ROOT/staging-entered ]]
[[ $(cat "$device/subdir/initramfs-test.img") == 'SUBDIR IMAGE' ]]
# The fd inspector can still be exiting after reporting the mount ID.
# Detach this test mount before exercising the valid filesystem root.
command umount -l "$TEST_ROOT/boot"
mount --bind "$device" "$TEST_ROOT/boot"
bash "$TEST_ROOT/datashur-maint" activate test
[[ $(command cat "$device/initramfs-test.img") == 'NEW VERIFIED IMAGE' ]]
[[ $(command cat "$device/subdir/initramfs-test.img") == 'SUBDIR IMAGE' ]]
[[ -e $TEST_ROOT/copy-entered ]]
printf 'ISOLATED_BOOT_MOUNT_OK\n'
''')

    def test_prepare_rejects_stacked_boot_and_workspace_before_copy(self):
        self.use_fixed_ram_mount_path()
        common = self.root / 'common.sh'
        common.write_text(common.read_text().replace('ds_ram() { return 0; }', '') +
                          '\nds_header_device() { [[ $1 == "$TEST_ROOT/inert-header-device" ]]; }\n')
        self.run_mount_namespace(r'''
mount --make-rprivate /
boot="$TEST_ROOT/boot"
ram="$TEST_RAM"
device="$TEST_ROOT/inert-header-device"
mount -t tmpfs none "$boot"
mount -t tmpfs -o mode=700 none "$ram"
export TEST_MODE=bind_root
export TEST_USB_DEV=$(command findmnt -rn -M "$boot" -o MAJ:MIN)
mount -t tmpfs none "$boot"
if bash "$TEST_ROOT/datashur-maint" prepare "$device" 2>"$TEST_ROOT/rejected"; then exit 1; fi
grep -Fq 'expected datAshur filesystem' "$TEST_ROOT/rejected"
[[ ! -e $ram/header.img ]]
command umount "$boot"
mount -t tmpfs -o mode=700 none "$ram"
if bash "$TEST_ROOT/datashur-maint" prepare "$device" 2>"$TEST_ROOT/rejected"; then exit 1; fi
grep -Fq 'dedicated tmpfs with noswap' "$TEST_ROOT/rejected"
[[ ! -e $ram/header.img && ! -e $ram/source-device ]]
command umount "$ram"
[[ ! -e $ram/header.img ]]
bash "$TEST_ROOT/datashur-maint" prepare "$device"
cmp "$device" "$ram/header.img"
printf 'ISOLATED_BOOT_MOUNT_OK\n'
''')

    def test_trial_output_requires_new_private_staging_on_workspace_mount(self):
        self.use_fixed_ram_mount_path()
        self.run_mount_namespace(r'''
mount --make-rprivate /
. "$TEST_ROOT/common.sh"
mount -t tmpfs none "$DS_RAM"
export TEST_MODE=trial_mount
owner="$DS_RAM/tmp/exitrd-scratch-current"
mkdir -p -m 700 "$owner"
export V56_EXITRD_SCRATCH="$owner" DRACUT_TMPDIR="$owner/dracut.fixture"
mkdir "$DRACUT_TMPDIR"
output="$owner/prova-test.img"
ds_output "$output" test
if ds_output "$owner/prova-other.img" test; then exit 1; fi
mkdir "$DS_RAM/tmp/unrelated"
ln -s "$DS_RAM/tmp/unrelated" "$owner/other-workspace"
if DRACUT_TMPDIR="$owner/other-workspace" ds_output "$output" test; then exit 1; fi
chmod 755 "$owner"
if ds_output "$output" test; then exit 1; fi
chmod 700 "$owner"
ln -s "$TEST_ROOT/boot/initramfs-test.img" "$output"
if ds_output "$output" test; then exit 1; fi
rm "$output"
touch "$output"
if ds_output "$output" test; then exit 1; fi
rm "$output"
mount -t tmpfs -o mode=700 none "$owner"
mkdir "$DRACUT_TMPDIR"
if ds_output "$output" test; then exit 1; fi
printf 'ISOLATED_BOOT_MOUNT_OK\n'
''')

    def test_direct_output_remains_on_real_mount_after_lazy_unmount_and_remount(self):
        self.env['force'] = 'yes'
        self.runner.write_text(self.runner.read_text().replace(
            'outfile="$TEST_ROOT/ram/prova-test.img"',
            'outfile="$TEST_ROOT/boot/initramfs-test.img"'))
        # Actual kernel mounts and descriptors; only UUID/ext4 metadata are
        # supplied by the inert fixture because user namespaces permit tmpfs.
        self.run_mount_namespace(r'''
mount --make-rprivate /
mount -t tmpfs -o mode=755 none "$TEST_ROOT/boot"
export TEST_MOUNT_ID=$(findmnt -rn -M "$TEST_ROOT/boot" -o ID)
umask 077
printf 'ORIGINAL USB IMAGE\n' > "$TEST_ROOT/boot/initramfs-test.img"
. "$TEST_ROOT/run-module"
command umount -l "$TEST_ROOT/boot"
[[ $(cat "$TEST_ROOT/boot/initramfs-test.img") == 'ORIGINAL ACTIVE IMAGE' ]]
mount -t tmpfs none "$TEST_ROOT/boot"
printf 'REMOUNTED USB IMAGE\n' > "$TEST_ROOT/boot/initramfs-test.img"
printf 'DIRECT IMAGE\n' > "$DRACUT_TMPDIR/initramfs.img"
# This is dracut 103's final publication operation, after module_install returns.
cp --reflink=auto "$DRACUT_TMPDIR/initramfs.img" "$outfile"
[[ $(cat "$outfile") == 'DIRECT IMAGE' ]]
[[ $(cat "$TEST_ROOT/boot/initramfs-test.img") == 'REMOUNTED USB IMAGE' ]]
command umount "$TEST_ROOT/boot"
[[ $(cat "$TEST_ROOT/boot/initramfs-test.img") == 'ORIGINAL ACTIVE IMAGE' ]]
printf 'ISOLATED_BOOT_MOUNT_OK\n'
''')

    def test_candidate_checks_scratch_before_dracut_or_receipt_removal(self):
        self.use_fixed_ram_mount_path()
        self.run_mount_namespace(r'''
mount --make-rprivate /
ram="$TEST_RAM"
mount -t tmpfs -o mode=700 none "$ram"
mkdir -m 700 "$ram/tmp" "$ram/peer" "$TEST_ROOT/backing"
printf 'DUMMY HEADER\n' > "$ram/header.img"
printf 'ORIGINAL' > "$ram/prova-test.img"
chmod 600 "$ram/prova-test.img"
printf 'RECEIPT' > "$ram/verified-test.sha256"
refused() {
    if TEST_MODE=overwrite_candidate bash "$TEST_ROOT/datashur-maint" candidate test; then
        printf 'candidate unexpectedly accepted the invalid scratch and ran dracut\n' >&2; exit 1
    fi
    [[ ! -e $TEST_ROOT/dracut-called && $(cat "$ram/verified-test.sha256") == RECEIPT ]]
    [[ $(cat "$ram/prova-test.img") == ORIGINAL ]]
}
for source in "$ram/peer" "$TEST_ROOT/backing"; do
    mount --bind "$source" "$ram/tmp"
    refused
    command umount "$ram/tmp"
done
chmod 0755 "$ram/tmp"
refused
rmdir "$ram/tmp"
ln -s peer "$ram/tmp"
refused
rm "$ram/tmp"
refused
mkdir -m 700 "$ram/tmp"
TEST_MODE=overwrite_candidate bash "$TEST_ROOT/datashur-maint" candidate test
[[ -e $TEST_ROOT/dracut-called && $(cat "$ram/verified-test.sha256") != RECEIPT ]]
printf 'ISOLATED_BOOT_MOUNT_OK\n'
''')

    def test_candidate_output_checks_its_own_mount_before_writing(self):
        self.use_fixed_ram_mount_path()
        self.run_mount_namespace(r'''
mount --make-rprivate /
. "$TEST_ROOT/common.sh"
export TEST_MODE=trial_mount
mount -t tmpfs none "$DS_RAM"
mkdir -m 700 "$DS_RAM/tmp"
output="$DS_RAM/prova-test.img"
write_candidate() {
    ds_output "$output" test || return 1
    printf 'NEW' > "$output"
}
write_candidate
force=yes write_candidate
printf 'RECEIPT' > "$DS_RAM/verified-test.sha256"
external="$TEST_ROOT/placeholder"
printf 'ORIGINAL' > "$external"
for source in "$external" "$DS_RAM/another-file"; do
    printf 'ORIGINAL' > "$source"
    mount --bind "$source" "$output"
    if force=yes write_candidate; then exit 1; fi
    if TEST_MODE=overwrite_candidate bash "$TEST_ROOT/datashur-maint" candidate test 2>"$TEST_ROOT/rejected"; then exit 1; fi
    grep -Fq 'Invalid RAM candidate path' "$TEST_ROOT/rejected"
    [[ $(cat "$source") == ORIGINAL ]]
    [[ ! -e $TEST_ROOT/dracut-called && $(cat "$DS_RAM/verified-test.sha256") == RECEIPT ]]
    command umount "$output"
done
command umount "$DS_RAM"
if write_candidate; then exit 1; fi
[[ ! -e $output ]]
printf 'ISOLATED_BOOT_MOUNT_OK\n'
''')

    def test_kernel_install_stage_rejects_mounted_output(self):
        self.run_mount_namespace(r'''
mount --make-rprivate /
. "$TEST_ROOT/common.sh"
findmnt() { command findmnt "$@"; }
export KERNEL_INSTALL_LAYOUT=other
KERNEL_INSTALL_STAGING_AREA=$(command mktemp -d /tmp/kernel-install.staging.XXXXXX)
stage=$KERNEL_INSTALL_STAGING_AREA
trap 'command umount -l "$stage" 2>/dev/null || :; rmdir "$stage"' EXIT
mount -t tmpfs -o mode=0700 none "$stage"
umask 077
export DRACUT_TMPDIR="$TEST_ROOT"
image="$stage/initrd"
ds_output "$image" test
touch "$image"
ds_output "$image" test
mount --bind "$TEST_ROOT/boot/initramfs-test.img" "$image"
if ds_output "$image" test; then exit 1; fi
printf 'ISOLATED_BOOT_MOUNT_OK\n'
''')

    def test_kernel_install_stage_requires_private_directory_and_output(self):
        self.run_mount_namespace(r'''
mount --make-rprivate /
. "$TEST_ROOT/common.sh"
findmnt() { command findmnt "$@"; }
export KERNEL_INSTALL_LAYOUT=other DRACUT_TMPDIR="$TEST_ROOT"
stage=$(command mktemp -d /tmp/kernel-install.staging.XXXXXX)
trap 'command umount -l "$stage" 2>/dev/null || :; rmdir "$stage"' EXIT
export KERNEL_INSTALL_STAGING_AREA="$stage"
mount -t tmpfs -o mode=0700 none "$stage"
image="$stage/initrd"
umask 077
printf 'PRIVATE IMAGE' > "$DRACUT_TMPDIR/synthetic-initrd"
publish() { ds_output "$image" test && command cp --reflink=auto "$DRACUT_TMPDIR/synthetic-initrd" "$image"; }
printf OLD > "$image"
chmod 0755 "$stage"
if publish; then echo 'accepted non-private staging directory' >&2; exit 1; fi
chmod 0700 "$stage"
chmod 0644 "$image"
if publish; then echo 'accepted readable staging file' >&2; exit 1; fi
chmod 0600 "$image"
ln "$image" "$stage/other-name"
if publish; then echo 'accepted staging file with two names' >&2; exit 1; fi
[[ $(cat "$image") == OLD ]]
rm "$stage/other-name"
# A single-UID namespace cannot chown to another mapped user. Model only
# the owner returned by stat, keeping the real path, mode and link count.
stat() {
    if [[ ${!#} == "$foreign" ]]; then
        command stat "$@" | sed -E 's/^0([ :])/1\1/'
    else
        command stat "$@"
    fi
}
for foreign in "$stage" "$image"; do
    if publish; then echo 'accepted foreign staging owner' >&2; exit 1; fi
done
unset -f stat
[[ $(cat "$image") == OLD ]]
publish
[[ $(stat -c '%a:%h' "$image") == 600:1 && $(cat "$image") == 'PRIVATE IMAGE' ]]
ln -s initrd "$stage/alias"
if ds_output "$stage/alias" test; then echo 'accepted noncanonical staging output' >&2; exit 1; fi
# dracut 103 normalizes outfile before installing modules.
ds_output "$(readlink -f "$stage/alias")" test
rm "$stage/initrd"
mkfifo -m 600 "$stage/initrd"
if ds_output "$image" test; then echo 'accepted non-regular output' >&2; exit 1; fi
printf 'ISOLATED_BOOT_MOUNT_OK\n'
''')

    def test_kernel_install_stage_rejects_unsafe_creation_acl(self):
        if not shutil.which('setfacl'):
            self.skipTest('setfacl unavailable for the ACL fixture')
        self.run_mount_namespace(r'''
mount --make-rprivate /
. "$TEST_ROOT/common.sh"
findmnt() { command findmnt "$@"; }
export KERNEL_INSTALL_LAYOUT=other
stage=$(command mktemp -d /tmp/kernel-install.staging.XXXXXX)
trap 'command umount -l "$stage" 2>/dev/null || :; rmdir "$stage"' EXIT
export KERNEL_INSTALL_STAGING_AREA="$stage"
mount -t tmpfs -o mode=0700 none "$stage"
export DRACUT_TMPDIR="$stage/work"
mkdir -m 700 "$DRACUT_TMPDIR"
umask 077
setfacl -d -m u::rwx,g::r-x,o::r-x "$DRACUT_TMPDIR" "$stage"
if ds_output "$stage/initrd" test; then echo 'accepted readable inherited permissions' >&2; exit 1; fi
[[ ! -e $stage/initrd ]]
setfacl -k "$DRACUT_TMPDIR"
ds_output "$stage/initrd" test
printf 'PRIVATE IMAGE' > "$DRACUT_TMPDIR/synthetic-initrd"
command cp --reflink=auto "$DRACUT_TMPDIR/synthetic-initrd" "$stage/initrd"
[[ $(stat -c '%a:%h' "$stage/initrd") == 600:1 ]]
printf 'ISOLATED_BOOT_MOUNT_OK\n'
''')

    def test_prepare_preserves_files_when_a_workspace_target_is_mounted(self):
        self.use_fixed_ram_mount_path()
        common = self.root / 'common.sh'
        common.write_text(common.read_text() +
                          '\nds_header_device() { [[ $1 == "$TEST_ROOT/inert-header-device" ]]; }\n')
        self.run_mount_namespace(r'''
mount --make-rprivate /
ram="$TEST_RAM"
mount -t tmpfs -o mode=700 none "$ram"
mkdir "$ram/tmp" "$TEST_ROOT/other"
printf 'OLD' > "$ram/header.img"
printf 'DEVICE' > "$ram/source-device"
printf 'EXTERNAL' > "$TEST_ROOT/other/file"
for name in header.img source-device tmp; do
    src="$TEST_ROOT/other/file"
    [[ $name != tmp ]] || src="$TEST_ROOT/other"
    mount --bind "$src" "$ram/$name"
    if bash "$TEST_ROOT/datashur-maint" prepare "$TEST_ROOT/inert-header-device" 2>"$TEST_ROOT/rejected"; then exit 1; fi
    grep -Fq "$name" "$TEST_ROOT/rejected"
    command umount "$ram/$name"
    [[ $(cat "$ram/header.img") == OLD && $(cat "$ram/source-device") == DEVICE ]]
    [[ $(cat "$TEST_ROOT/other/file") == EXTERNAL ]]
done
bash "$TEST_ROOT/datashur-maint" prepare "$TEST_ROOT/inert-header-device"
cmp "$ram/header.img" "$TEST_ROOT/inert-header-device"
printf 'ISOLATED_BOOT_MOUNT_OK\n'
''')

    def test_verify_never_writes_header_to_a_mounted_destination(self):
        self.env['TRIAL_VERIFY'] = str(BASE / 'exitrd/header-verify.sh')
        self.run_mount_namespace(r'''
mount --make-rprivate /
dest="$TEST_ROOT/ram/header-verifica.img"
export TEST_MOUNT_ID=$(findmnt -rn -T "$TEST_ROOT/boot" -o ID)
external="$TEST_ROOT/header-copy"
printf 'EXTERNAL' > "$external"
touch "$dest"
mount --bind "$external" "$dest"
bash "$TEST_ROOT/datashur-maint" activate test
[[ $(cat "$external") == EXTERNAL ]]
command umount "$dest"
dest="$TEST_ROOT/ram/moduli-verifica"
mount --bind "$external" "$dest"
if bash "$TEST_ROOT/datashur-maint" activate test 2>"$TEST_ROOT/rejected"; then exit 1; fi
grep -Fq 'moduli-verifica' "$TEST_ROOT/rejected"
. "$TEST_ROOT/common.sh"
# A trial can also run with an older installed library.
unset -f ds_plain_entry
. "$TRIAL_VERIFY"
mount --bind "$external" "$DS_RAM/header-verifica.img"
verify_image test
[[ $(cat "$external") == EXTERNAL ]]
printf 'ISOLATED_BOOT_MOUNT_OK\n'
''')

    def test_activation_rejects_uefi_even_if_members_match(self):
        self.image.write_bytes(b'MZ\x00fixture with readable .initrd section')
        self.record.write_text(f'{digest(self.image.read_bytes())}  {self.image}\n')
        result = self.run_cli('activate', 'test')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('standalone initramfs', result.stderr)
        self.assertEqual(self.active.read_bytes(), b'ORIGINAL ACTIVE IMAGE\n')

    def test_raw_crc_passthrough_is_scoped_to_the_main_archive_in_both_readers(self):
        self.env['TEST_EXITRD_MODULE'] = 'no'
        trial = self.root / 'header-verify.sh'
        trial.write_text((BASE / 'exitrd/header-verify.sh').read_text())
        # Redirect the packaged dracut-103 skipcpio to a controllable reader.
        for path in (trial, self.script):
            path.write_text(path.read_text().replace('/usr/lib/dracut/skipcpio',
                                                     '"$TEST_ROOT/skipcpio"'))
        verifier = self.redirect_header_inventory_checker()
        verifier.write_text('raise SystemExit(0)\n')
        verifier.chmod(0o644)
        skipper = self.root / 'skipcpio'
        skipper.write_text('#!/bin/bash\n'
                           'echo probe >> "$TEST_ROOT/probes"\n'
                           'case $FORMAT in\n'
                           '  early|failed) printf 070702; head -c 100000 /dev/zero ;;\n'
                           '  unknown-early) printf JUNK ;;\n'
                           'esac\n'
                           '[[ $FORMAT != failed ]]\n')
        skipper.chmod(0o755)
        with (self.root / 'common.sh').open('a') as common:
            common.write(r'''
lsinitrd() {
    # Model the format gate in xzcat. A broad inherited --force would admit
    # the unknown image too. The full command is covered with upstream dracut.
    case $FORMAT in
        raw|early|failed|unknown*)
            [[ ${XZ_DEFAULTS:-} == --force && -z ${XZ_OPT:-} ]] || return 1 ;;
        newc)
            [[ -z ${XZ_DEFAULTS:-} && -z ${XZ_OPT:-} ]] || return 1 ;;
    esac
    case "$1:$2" in
        -f:luks/header.img) printf 'DUMMY HEADER\n' ;;
        -f:etc/crypttab) printf 'DUMMY CRYPTTAB\n' ;;
        -f:usr/lib/dracut/modules.txt) printf '%s\n' crypt systemd-cryptsetup i18n qubes-pciback datashur-maint ;;
        *) return 1 ;;
    esac
}
''')
        for name, prefix, success, probes in (
                ('raw', b'070702', True, 0), ('early', b'070701', True, 1),
                ('newc', b'070701', True, 1), ('unknown', b'JUNK', False, 0),
                ('unknown-early', b'070701', False, 1), ('failed', b'070701', False, 1)):
            self.image.write_bytes(prefix + b' inert test bytes')
            for entrypoint in ('maintenance', 'trial'):
                with self.subTest(format=name, entrypoint=entrypoint):
                    probe_log = self.root / 'probes'
                    probe_log.write_text('')
                    self.env.update(FORMAT=name, XZ_DEFAULTS='--force', XZ_OPT='--force')
                    if entrypoint == 'maintenance':
                        result = self.run_cli('candidate', 'test', mode='prepared_fixture')
                    else:
                        script = '. "$TEST_ROOT/common.sh"; . "$TEST_ROOT/header-verify.sh"; verify_image test'
                        result = run_fixture_command(['bash', '-eu', '-c', script], timeout=10,
                                                     env=self.env)
                    self.assertEqual(result.returncode == 0, success, result.stderr)
                    self.assertEqual(probe_log.read_text().splitlines(), ['probe'] * probes)

    def redirect_header_inventory_checker(self):
        verifier = self.root / 'exitrd/candidate-verify.py'
        verifier.parent.mkdir(mode=0o755)
        self.script.write_text(self.script.read_text().replace('/usr/local/lib/v56-exitrd/candidate-verify.py',
                                                               shlex.quote(str(verifier))))
        return verifier

    def test_header_inventory_failure_stops_candidate_for_each_supported_compressor(self):
        self.env['TEST_EXITRD_MODULE'] = 'no'
        verifier = self.redirect_header_inventory_checker()
        calls = self.root / 'inventory-invocation'
        verifier.write_text('import sys\nfrom pathlib import Path\n'
                            f'Path({str(calls)!r}).write_text(repr(sys.argv[1:]))\n'
                            'raise SystemExit(23)\n')
        verifier.chmod(0o644)
        for prefix in (b'070702', bytes.fromhex('02214c18'), bytes.fromhex('1f8b'), b'BZh',
                       bytes.fromhex('fd377a585a00'), bytes.fromhex('28b52ffd'), bytes.fromhex('5d00')):
            with self.subTest(prefix=prefix):
                calls.unlink(missing_ok=True)
                self.image.write_bytes(prefix + b' inert image')
                result = self.run_cli('candidate', 'test', mode='prepared_fixture')
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.record.exists())
                self.assertEqual(calls.read_text(), repr(['--header-inventory', '--kernel', 'test',
                                                          '--image', str(self.image)]))
                self.assertEqual(self.active.read_bytes(), b'ORIGINAL ACTIVE IMAGE\n')

    def test_candidate_checks_supported_formats_with_the_existing_header_verifier(self):
        self.env['TEST_EXITRD_MODULE'] = 'no'
        verifier = self.redirect_header_inventory_checker()
        for prefix, supported in ((b'070702', False), (bytes.fromhex('02214c18'), False),
                                  (bytes.fromhex('1f8b'), True)):
            with self.subTest(prefix=prefix):
                self.image.write_bytes(prefix + b' inert standalone image')
                result = self.run_cli('candidate', 'test', mode='prepared_fixture')
                self.assertEqual(result.returncode == 0, supported, result.stderr)
                if not supported:
                    self.assertIn('inventory verifier', result.stderr)
                    self.assertEqual(self.active.read_bytes(), b'ORIGINAL ACTIVE IMAGE\n')
        calls = self.root / 'header-only-check'
        verifier.write_text(f'from pathlib import Path\nPath({str(calls)!r}).touch()\n'
                            'print("header checker detail")\n')
        verifier.chmod(0o644)
        result = self.run_cli('candidate', 'test', mode='prepared_fixture')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'CANDIDATE_VERIFIED_IN_RAM')
        self.assertTrue(calls.exists())
        calls.unlink()
        verifier.chmod(0o666)
        result = self.run_cli('candidate', 'test', mode='prepared_fixture')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Untrusted inventory verifier', result.stderr)
        self.assertFalse(calls.exists())
        verifier.chmod(0o644)
        # An image with the exitrd module skips the header-only scanner.
        self.env['TEST_EXITRD_MODULE'] = 'yes'
        result = self.run_cli('candidate', 'test', mode='prepared_fixture')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(calls.exists())

    def test_direct_uefi_build_stops_before_header_copy(self):
        result = subprocess.run(['bash', '-p', str(self.runner)], env=self.env | {'uefi': 'yes'},
                                text=True, capture_output=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('standalone initramfs', result.stderr)
        self.assertFalse((self.ram / 'tmp/dracut.fixture/init/luks/header.img').exists())

    def test_driverless_outer_build_stops_before_header_copy(self):
        header = self.ram / 'tmp/dracut.fixture/init/luks/header.img'
        env = self.env | {'force': 'yes'}
        result = subprocess.run(['bash', '-p', str(self.runner)], env=env | {'no_kernel': 'yes'},
                                text=True, capture_output=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('--no-kernel', result.stderr)
        self.assertFalse(header.exists())
        subprocess.run(['bash', '-p', str(self.runner)], env=env | {'no_kernel': 'no'},
                       check=True, timeout=5)
        self.assertEqual(header.read_bytes(), (self.ram / 'header.img').read_bytes())

    def test_candidate_can_include_exitrd_without_persistent_dracut_setting(self):
        self.env['TEST_READ_MODULES_FROM_IMAGE'] = 'yes'
        # Model dracut with the module installed but absent from its configuration.
        # Save its module selection in the generated image so a later CLI process
        # can inspect the same candidate during activation.
        with (self.root / 'common.sh').open('a') as f:
            f.write(r'''
dracut() {
    local modules="crypt systemd-cryptsetup i18n qubes-pciback datashur-maint"
    while (( $# )); do
        if [[ $1 == --force-add && ${2:-} == v56-exitrd ]]; then modules+=" v56-exitrd"; fi
        shift
    done
    printf '%s\n' $modules > "$DS_RAM/prova-test.img"
}
''')
        self.report.unlink()
        candidate = self.run_cli('candidate', 'test')
        self.assertEqual(candidate.returncode, 0, candidate.stderr)
        self.assertIn(b'v56-exitrd', self.image.read_bytes().splitlines())
        self.assertIn('python3 -I ./exitrd-r6.py verify test', self.assert_exitrd_activation_refused())
        self.report.write_text(json.dumps(self.report_fields(), indent=2, sort_keys=True) + '\n')
        self.report.chmod(0o600)
        active = self.run_cli('activate', 'test')
        self.assertEqual(active.returncode, 0, active.stderr)
        self.assertEqual(self.active.read_bytes(), self.image.read_bytes())

    def test_candidate_requests_standalone_initramfs(self):
        common = self.root / 'common.sh'
        with common.open('a') as f:
            f.write('\ndracut() { for arg do [[ $arg != --no-uefi ]] || return 0; done; return 42; }\n')
        result = self.run_cli('candidate', 'test')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('CANDIDATE_VERIFIED_IN_RAM', result.stdout)

    def test_kernel_install_uses_supplied_image_before_copy_to_boot(self):
        self.image.unlink()
        common = self.root / 'common.sh'
        # Exercise ds_kernel with both roots redirected inside the fixture.
        source = common.read_text().replace('ds_kernel() { return 0; }', '')
        source = source.replace('/boot/vmlinuz-', '$TEST_ROOT/boot/vmlinuz-')
        common.write_text(source.replace('/lib/modules/', '$TEST_ROOT/modules/'))
        self.run_mount_namespace(r'''
mount --make-rprivate /
. "$TEST_ROOT/common.sh"
ds_boot() { :; }
findmnt() {
    if [[ ${!#} == FSTYPE ]]; then command findmnt "$@"; else printf '%s\n' "$DS_RAM"; fi
}
kernel=test
install_items=()
DRACUT_TMPDIR="$DS_RAM/tmp/dracut.fixture"
initdir="$DRACUT_TMPDIR/init"
mkdir -p "$initdir" "$TEST_ROOT/modules/test"
stage=$(command mktemp -d /tmp/kernel-install.staging.XXXXXX)
trap 'command umount -l "$stage" 2>/dev/null || :; rmdir "$stage"' EXIT
mount -t tmpfs -o mode=0700 none "$stage"
KERNEL_INSTALL_STAGING_AREA=$stage
KERNEL_INSTALL_LAYOUT=other
kernel_image="$TEST_ROOT/modules/test/vmlinuz"
printf 'KERNEL' > "$kernel_image"
outfile="$stage/initrd"
ds_build_guard
if kernel_image="$stage/missing" ds_build_guard; then exit 1; fi
ln -s "$kernel_image" "$stage/link"
kernel_image="$stage/link" ds_build_guard
ln -s "$stage/missing" "$stage/dangling"
if kernel_image="$stage/dangling" ds_build_guard; then exit 1; fi
touch "$stage/empty"
ln -s "$stage/empty" "$stage/empty-link"
if kernel_image="$stage/empty-link" ds_build_guard; then exit 1; fi
if kernel_image="$stage" ds_build_guard; then exit 1; fi
if kernel=other ds_build_guard; then exit 1; fi
outfile="$DS_RAM/prova-test.img"
if ds_build_guard; then echo 'accepted candidate without BOOT kernel' >&2; exit 1; fi
outfile="$TEST_ROOT/boot/initramfs-test.img"
if ds_build_guard 2>"$TEST_ROOT/rejected"; then exit 1; fi
grep -Fq 'dom0 kernel or its modules' "$TEST_ROOT/rejected"
outfile="$DS_RAM/prova-test.img"
ln -s "$kernel_image" "$TEST_ROOT/boot/vmlinuz-test"
if ds_build_guard; then echo 'accepted symlink for BOOT kernel' >&2; exit 1; fi
rm "$TEST_ROOT/boot/vmlinuz-test"
cp "$kernel_image" "$TEST_ROOT/boot/vmlinuz-test"
ds_build_guard
printf 'ISOLATED_BOOT_MOUNT_OK\n'
''')

    def test_kernel_only_build_stops_before_replacing_active_image(self):
        # Match the defaults and dispatch in dracut 103: only installkernel is
        # called in --kernel-only mode. Normal builds may invoke it too.
        self.active.chmod(0o600)
        script = '''
dfatal() { printf '%s\n' "$*" >&2; }
installkernel() { :; }
source "$1"
if [[ $kernel_only != yes ]]; then install; fi
installkernel || exit 1
printf 'BUILT' > "$outfile"
'''
        self.env['force'] = 'yes'
        driver = self.runner.read_text().split('. ' + shlex.quote(str(self.module)))[0] + script
        driver = driver.replace('outfile="$TEST_ROOT/ram/prova-test.img"',
                                'outfile="$TEST_ROOT/boot/initramfs-test.img"')
        command = ['bash', '-p', '-c', driver, 'test', str(self.module)]
        result = subprocess.run(command, env=self.env | {'kernel_only': 'yes'},
                                text=True, capture_output=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.active.read_bytes(), b'ORIGINAL ACTIVE IMAGE\n')
        subprocess.run(command, env=self.env | {'kernel_only': 'no'}, check=True, timeout=5)
        self.assertEqual(self.active.read_bytes(), b'BUILT')

    def test_direct_boot_link_cannot_redirect_a_build_to_the_ram_candidate(self):
        config = BASE / 'datashur/99-datashur-maint.conf'
        self.active.unlink()
        self.active.symlink_to(self.image)
        original = self.image.read_bytes()
        # Fedora dracut 103 sources configuration after parsing the requested
        # output, chooses a default if needed, then canonicalizes before install.
        original_assignment = 'outfile="$TEST_ROOT/ram/prova-test.img"'
        dracut_order = """
outfile=$1
source "$2"
outfile=$(readlink -f -- "${outfile:-$TEST_ROOT/boot/initramfs-test.img}")
"""
        runner = self.runner.read_text().replace(original_assignment, dracut_order)
        self.runner.write_text(runner + 'printf "NEW BUILD" > "$outfile"\n')
        command = ['bash', '-p', str(self.runner)]
        env = self.env | {'force': 'yes'}
        for requested in (str(self.active), '', self.active.name):
            with self.subTest(requested=requested):
                result = subprocess.run([*command, requested, str(config)], cwd=self.boot,
                                        env=env, text=True, capture_output=True, timeout=5)
                self.assertNotEqual(result.returncode, 0, result.stderr)
                self.assertIn('output', result.stderr)
                self.assertEqual(self.image.read_bytes(), original)
                self.assertTrue(self.active.is_symlink())
        # An explicitly requested RAM image remains legitimate even if the
        # unused BOOT entry is broken. Relative outputs work from that directory.
        subprocess.run([*command, self.image.name, str(config)], cwd=self.ram, env=env,
                       text=True, capture_output=True, check=True, timeout=5)
        self.assertEqual(self.image.read_bytes(), b'NEW BUILD')
        # With --rebuild and no explicit output, dracut has already resolved
        # the rebuild input by the time the config sees it. Reject ambiguity.
        self.image.write_bytes(original)
        result = subprocess.run([*command, str(self.image), str(config)], cwd=self.ram,
                                env=env | {'rebuild_file': str(self.image)},
                                text=True, capture_output=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('BOOT output symlink', result.stderr)
        self.assertEqual(self.image.read_bytes(), original)
        # A distinct rebuild input leaves the explicit output unambiguous.
        subprocess.run([*command, self.image.name, str(config)], cwd=self.ram,
                       env=env | {'rebuild_file': str(self.root / 'other.img')},
                       text=True, capture_output=True, check=True, timeout=5)

    def test_direct_output_rejects_file_mounts_and_accepts_new_images(self):
        self.runner.write_text(self.runner.read_text().replace(
            'outfile="$TEST_ROOT/ram/prova-test.img"',
            'outfile="$TEST_ROOT/boot/initramfs-test.img"'))
        self.run_mount_namespace(r'''
mount --make-rprivate /
device="$TEST_ROOT/device"
other="$TEST_ROOT/other"
mkdir "$device" "$other"
mount -t tmpfs -o mode=755 none "$device"
mount -t tmpfs none "$other"
mount --bind "$device" "$TEST_ROOT/boot"
export TEST_MODE=bind_root
export TEST_USB_DEV=$(command findmnt -rn -M "$device" -o MAJ:MIN)
image="$TEST_ROOT/boot/initramfs-test.img"
printf 'ACTIVE' > "$image"
for source in "$device/other-file" "$other/other-file"; do
    printf 'UNCHANGED' > "$source"
    mount --bind "$source" "$image"
    if bash -p "$TEST_ROOT/run-module" 2>"$TEST_ROOT/rejected"; then exit 1; fi
    grep -Fq 'output file is a mount point' "$TEST_ROOT/rejected"
    [[ $(cat "$source") == UNCHANGED && $(cat "$device/initramfs-test.img") == ACTIVE ]]
    command umount "$image"
done
rm "$image"
. "$TEST_ROOT/run-module"
printf 'NEW DIRECT IMAGE' > "$DRACUT_TMPDIR/initramfs.img"
cp --reflink=auto "$DRACUT_TMPDIR/initramfs.img" "$outfile"
[[ $(cat "$image") == 'NEW DIRECT IMAGE' ]]
printf 'ISOLATED_BOOT_MOUNT_OK\n'
''')

    def test_concurrent_direct_build_requires_force_for_boot_image(self):
        self.check_concurrent_direct_build(self.active)

    def test_concurrent_direct_build_requires_force_for_ram_candidate(self):
        self.check_concurrent_direct_build(self.image)

    def check_concurrent_direct_build(self, destination):
        destination.unlink()
        runner = self.runner.read_text().replace('dracut.fixture', 'dracut.$BUILD').replace(
            'outfile="$TEST_ROOT/ram/prova-test.img"', 'outfile=' + shlex.quote(str(destination)))
        # Dracut 103 checks outfile before it calls module_install. Pause one
        # build here while the other completes its guarded publication.
        runner = runner.replace('install_items=()', '''
[[ ! -f $outfile || -n ${force:-} ]]
if [[ $BUILD == delayed ]]; then
    : > "$TEST_ROOT/entered"
    while [[ ! -e $TEST_ROOT/release ]]; do sleep .02; done
fi
install_items=()''')
        self.runner.write_text(runner + '''
umask 077
printf '%s' "$BUILD" > "$DRACUT_TMPDIR/initramfs.img"
cp --reflink=auto "$DRACUT_TMPDIR/initramfs.img" "$outfile"
''')
        command = ['bash', '-p', str(self.runner)]
        self.env['BUILD'] = 'delayed'
        with self.start_paused_command(command, 'normal') as delayed:
            subprocess.run(command, env=self.env | {'BUILD': 'first'}, check=True, timeout=5)
            (self.root / 'release').touch()
            _, error = finish_fixture(delayed, timeout=5)
        self.assertNotEqual(delayed.returncode, 0)
        self.assertIn('--force', error)
        self.assertEqual(destination.read_bytes(), b'first')
        subprocess.run(command, env=self.env | {'BUILD': 'replacement', 'force': 'yes'},
                       check=True, timeout=5)
        self.assertEqual(destination.read_bytes(), b'replacement')

    def test_existing_direct_image_requires_private_mode_and_single_link(self):
        self.env['force'] = 'yes'
        self.runner.write_text(self.runner.read_text().replace(
            'outfile="$TEST_ROOT/ram/prova-test.img"',
            'outfile="$TEST_ROOT/boot/initramfs-test.img"') +
            'umask 077\nprintf "INERT IMAGE" > "$DRACUT_TMPDIR/initramfs.img"\n'
            'cp --reflink=auto "$DRACUT_TMPDIR/initramfs.img" "$outfile"\n')
        original = self.active.read_bytes()
        for mode, linked in [(0o644, False), (0o620, False), (0o600, True)]:
            with self.subTest(mode=oct(mode), linked=linked):
                self.active.chmod(mode)
                if linked:
                    os.link(self.active, self.boot / 'other-name')
                result = subprocess.run(['bash', '-p', str(self.runner)], env=self.env,
                                        text=True, capture_output=True, timeout=5)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('private root-owned file with a single link', result.stderr)
                self.assertEqual(self.active.read_bytes(), original)
                self.assertEqual(self.active.stat().st_mode & 0o777, mode)
        (self.boot / 'other-name').unlink()
        subprocess.run(['bash', '-p', str(self.runner)], env=self.env, check=True, timeout=5)
        self.assertEqual(self.active.read_bytes(), b'INERT IMAGE')
        self.assertEqual(self.active.stat().st_mode & 0o777, 0o600)

    def test_activation_rejects_directory_writable_by_others(self):
        self.boot.chmod(0o775)
        original = self.active.read_bytes()
        result = self.run_cli('activate', 'test')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('BOOT directory must be root-owned', result.stderr)
        self.assertFalse((self.root / 'staging-entered').exists())
        self.assertEqual(self.active.read_bytes(), original)

    def test_existing_direct_image_owned_by_other_user_is_rejected(self):
        self.active.chmod(0o600)
        other_uid = 1 if os.geteuid() == 0 else 0
        try:
            os.chown(self.active, other_uid, -1)
        except OSError as exc:
            if exc.errno not in (errno.EPERM, errno.EINVAL):
                raise
            # A single-UID runner cannot chown the file. Model only its UID,
            # retaining the real mode, link count, path and mount checks.
            with (self.root / 'common.sh').open('a') as common:
                common.write('''
stat() {
    if [[ $1 == -c && $2 == '%u %a %h' && ${!#} == */initramfs-test.img ]]; then
        printf '%s ' "$((EUID + 1))"
        command stat -c '%a %h' -- "${!#}"
    else
        command stat "$@"
    fi
}
''')
        self.runner.write_text(self.runner.read_text().replace(
            'outfile="$TEST_ROOT/ram/prova-test.img"', 'outfile="$TEST_ROOT/boot/initramfs-test.img"'))
        result = subprocess.run(['bash', '-p', str(self.runner)], env=self.env, text=True,
                                capture_output=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('private root-owned file with a single link', result.stderr)

    def set_readable_default_acl(self, *directories):
        if not shutil.which('setfacl'):
            self.skipTest('setfacl unavailable for the ACL fixture')
        for directory in directories:
            acl = subprocess.run(['setfacl', '-d', '-m', 'u::rwx,g::r-x,o::---', directory],
                                 text=True, capture_output=True, timeout=5)
            if acl.returncode and 'Operation not supported' in acl.stderr:
                self.skipTest('POSIX default ACLs unavailable on fixture filesystem')
            self.assertEqual(acl.returncode, 0, acl.stderr)

    def test_new_direct_image_cannot_inherit_readable_default_acl(self):
        self.active.unlink()
        work = self.ram / 'tmp/dracut.fixture'
        work.mkdir()
        self.set_readable_default_acl(work, self.boot)
        self.runner.write_text(self.runner.read_text().replace(
            'outfile="$TEST_ROOT/ram/prova-test.img"', 'outfile="$TEST_ROOT/boot/initramfs-test.img"') +
            'umask 077\nprintf "NEW IMAGE" > "$DRACUT_TMPDIR/initramfs.img"\n'
            'cp --reflink=auto "$DRACUT_TMPDIR/initramfs.img" "$outfile"\n')
        result = subprocess.run(['bash', '-p', str(self.runner)], env=self.env, text=True,
                                capture_output=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('default ACL', result.stderr)
        self.assertFalse(self.active.exists())
        subprocess.run(['setfacl', '-k', work], check=True, timeout=5)
        subprocess.run(['bash', '-p', str(self.runner)], env=self.env, check=True, timeout=5)
        self.assertEqual(self.active.read_bytes(), b'NEW IMAGE')
        self.assertEqual(self.active.stat().st_mode & 0o777, 0o600)

    def test_candidate_with_inherited_acl_cannot_publish_a_receipt(self):
        self.image.unlink()
        work = self.ram / 'tmp/dracut.fixture'
        work.mkdir()
        self.set_readable_default_acl(work, self.ram)
        with self.runner.open('a') as script:
            script.write('umask 077\nprintf "NEW IMAGE" > "$DRACUT_TMPDIR/initramfs.img"\n'
                         'cp --reflink=auto "$DRACUT_TMPDIR/initramfs.img" "$outfile"\n')
        result = self.run_cli('candidate', 'test', mode='module_build')
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('default ACL', result.stderr)
        self.assertFalse(self.image.exists())
        self.assertFalse(self.record.exists())
        # A forced copy into an existing private inode preserves its mode.
        self.image.touch(mode=0o600)
        result = self.run_cli('candidate', 'test', mode='module_build')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.image.read_bytes(), b'NEW IMAGE')
        self.assertEqual(stat.S_IMODE(self.image.stat().st_mode), 0o600)
        self.assertTrue(self.record.exists())
        # A default ACL on just the output directory need not prevent creation.
        self.image.unlink()
        (work / 'initramfs.img').unlink()
        subprocess.run(['setfacl', '-k', work], check=True, timeout=5)
        result = self.run_cli('candidate', 'test', mode='module_build')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(stat.S_IMODE(self.image.stat().st_mode), 0o600)

    def test_candidate_refuses_a_nonprivate_dracut_output_before_recording_success(self):
        with self.runner.open('a') as script:
            script.write('chmod 0640 "$outfile"\n')
        result = self.run_cli('candidate', 'test', mode='module_build')
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('private root-owned file', result.stderr)
        self.assertFalse(self.record.exists())

    def test_new_trial_image_checks_inherited_acl_before_dracut_copies(self):
        stage = self.ram / 'tmp/exitrd-scratch-acl'
        stage.mkdir(mode=0o700)
        work = stage / 'dracut.fixture'
        work.mkdir()
        self.set_readable_default_acl(work, stage)
        self.env['V56_EXITRD_SCRATCH'] = str(stage)
        runner = self.runner.read_text().replace('$TEST_ROOT/ram/tmp/dracut.fixture', str(work))
        self.runner.write_text(runner.replace('$TEST_ROOT/ram/prova-test.img', str(stage / 'prova-test.img')))
        self.run_mount_namespace(r'''
if bash -p "$TEST_ROOT/run-module" 2>"$TEST_ROOT/trial-error"; then exit 1; fi
grep -Fq 'default ACL' "$TEST_ROOT/trial-error"
[[ ! -e "$V56_EXITRD_SCRATCH/prova-test.img" ]]
setfacl -k "$V56_EXITRD_SCRATCH/dracut.fixture"
bash -p "$TEST_ROOT/run-module"
printf 'ISOLATED_BOOT_MOUNT_OK\n'
''')

    def test_direct_crypttab_directory_overlay_is_rejected(self):
        self.image.unlink()
        overlay = self.root / 'overlay'
        overlay.mkdir()
        (overlay / 'crypttab').write_text('HOST PHYSICAL HEADER\n')
        runner = self.runner.read_text().replace(
            'install_items=()',
            'install_items=()\ninclude_src=("$TEST_ROOT/overlay")\n'
            'include_target=("/etc/../etc")')
        runner += 'cp -a "$TEST_ROOT/overlay/." "$initdir/etc/"\n'
        self.runner.write_text(runner)
        result = subprocess.run(['bash', '-p', str(self.runner)], text=True,
                                capture_output=True, timeout=5, env=self.env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('crypttab', result.stderr)
        self.assertFalse((self.ram / 'tmp/dracut.fixture/init/luks/header.img').exists())

    def test_direct_header_directory_overlay_is_rejected(self):
        self.image.unlink()
        overlay = self.root / 'overlay'
        overlay.mkdir()
        (overlay / 'header.img').write_text('STALE HEADER\n')
        runner = self.runner.read_text().replace(
            'install_items=()',
            'install_items=()\ninclude_src=("$TEST_ROOT/overlay")\n'
            'include_target=("/luks/../luks")')
        runner += 'cp -a "$TEST_ROOT/overlay/." "$initdir/luks/"\n'
        self.runner.write_text(runner)
        result = subprocess.run(['bash', '-p', str(self.runner)], text=True,
                                capture_output=True, timeout=5, env=self.env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('luks/header.img', result.stderr)
        self.assertFalse((self.ram / 'tmp/dracut.fixture/init/luks/header.img').exists())

    def test_directory_overlay_may_supply_a_link_but_another_cannot_write_through_it(self):
        self.image.unlink()
        aliases = self.root / 'aliases'
        aliases.mkdir()
        (aliases / 'alias').symlink_to('../etc')
        files = self.root / 'files'
        files.mkdir()
        (files / 'crypttab').write_text('fixture')
        runner = self.runner.read_text().replace(
            'install_items=()', 'install_items=()\ninclude_src=("$TEST_ROOT/aliases" "$TEST_ROOT/files")\n'
            'include_target=(/optional "$OVERLAY_TARGET")')
        self.runner.write_text(runner)
        for target, accepted in [('/optional/alias', False), ('/unrelated', True)]:
            with self.subTest(target=target):
                result = subprocess.run(['bash', '-p', str(self.runner)],
                                        env=self.env | {'OVERLAY_TARGET': target}, capture_output=True,
                                        text=True, timeout=5)
                self.assertEqual(result.returncode == 0, accepted, result.stderr)
                if not accepted:
                    self.assertIn('--include', result.stderr)

    def test_directory_overlay_rejects_a_nested_destination_alias(self):
        self.image.unlink()
        overlay = self.root / 'overlay'
        (overlay / 'nested').mkdir(parents=True)
        (overlay / 'nested/crypttab').write_text('fixture')
        runner = self.runner.read_text().replace(
            'install_items=()', 'install_items=()\nmkdir -p "$initdir/optional" "$initdir/etc"\n'
            'ln -s ../etc "$initdir/optional/nested"\ninclude_src=("$TEST_ROOT/overlay")\n'
            'include_target=(/optional)')
        self.runner.write_text(runner)
        result = subprocess.run(['bash', '-p', str(self.runner)], env=self.env, capture_output=True,
                                text=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('--include', result.stderr)

    def test_direct_overlay_elsewhere_is_preserved(self):
        self.image.unlink()
        overlay = self.root / 'overlay'
        overlay.mkdir()
        (overlay / 'notice').write_text('INCLUDED FILE\n')
        self.runner.write_text(self.runner.read_text().replace(
            'install_items=()',
            'install_items=()\ninclude_src=("$TEST_ROOT/overlay")\n'
            'include_target=("/opt/example")') +
            'mkdir -p "$initdir/opt/example"\n'
            'cp -a "$TEST_ROOT/overlay/." "$initdir/opt/example/"\n')
        result = subprocess.run(['bash', '-p', str(self.runner)], text=True,
                                capture_output=True, timeout=5, env=self.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.ram / 'tmp/dracut.fixture/init/opt/example/notice').read_text(),
                         'INCLUDED FILE\n')
        self.assertEqual((self.ram / 'tmp/dracut.fixture/init/etc/crypttab').read_text(),
                         'DUMMY CRYPTTAB\n')
        self.assertEqual((self.ram / 'tmp/dracut.fixture/init/luks/header.img').read_bytes(),
                         (self.ram / 'header.img').read_bytes())

    def check_direct_build_blocks_prepare(self, mode):
        self.image.unlink()
        with self.start_paused_command(['bash', '-p', str(self.runner)], mode) as proc:
            original = (self.ram / 'header.img').read_bytes()
            result = self.run_cli('prepare', str(self.device), mode='prepare_copy')
            self.assertNotEqual(result.returncode, 0, 'prepare raced a direct header build')
            self.assertIn('Another datashur-maint operation', result.stderr)
            self.assertEqual((self.ram / 'header.img').read_bytes(), original)
            (self.root / 'release').touch()
            stdout, stderr = finish_fixture(proc, timeout=5)
        self.assertEqual(proc.returncode, 0, stderr)
        built = self.ram / 'tmp/dracut.fixture/init/luks/header.img'
        self.assertEqual(built.read_bytes(), original)
        self.assert_lock_available()

    def test_addon_first_shares_lock_before_guard_and_through_base_module(self):
        self.image.unlink()
        common = self.root / 'common.sh'
        text = (BASE / 'exitrd/module-setup.sh').read_text()
        addon = self.root / 'addon.sh'
        addon.write_text(text.replace('/usr/local/lib/datashur-maint/common.sh',
                                      shlex.quote(str(common)))
                         .replace('/run/datashur-maint.lock', shlex.quote(str(self.lock)))
                         .replace('/usr/bin/python3 -I /usr/local/lib/v56-exitrd/payload-builder.py',
                                  'inert_builder'))
        harness = self.runner.read_text().split('. ' + shlex.quote(str(self.module)))[0] + r'''
dfatal() { echo "$*" >&2; }
inert_builder() {
    while (( $# )); do
        if [[ $1 == --work ]]; then
            printf payload > "$2/payload.cpio"
            printf metadata > "$2/metadata.json"
            break
        fi
        shift
    done
}
inst_simple() { cp "$1" "$initdir$2"; }
inst_multiple() { :; }
inst_hook() { :; }
moddir="$TEST_ROOT"
. "$TEST_ROOT/addon.sh"
install
[[ /proc/self/fd/$DS_LOCK_FD -ef "$TEST_ROOT/datashur-maint.lock" ]]
if flock -n "$TEST_ROOT/datashur-maint.lock" true; then exit 8; fi
if [[ -n ${EXPECTED_LOCK:-} ]]; then [[ $DS_LOCK_FD == "$EXPECTED_LOCK" ]]; fi
if [[ $LIBRARY_KIND == current ]]; then
    first=$DS_LOCK_FD
    . "$TEST_ROOT/module-setup.sh"
    install
    [[ $first == "$DS_LOCK_FD" && -s $initdir/luks/header.img ]]
fi
'''
        for library in ('current', 'legacy'):
            if library == 'legacy':
                with common.open('a') as out:
                    out.write('unset -f ds_build_lock\n')
            env = self.env | {'LIBRARY_KIND': library, 'RECORD_HEADER_GUARD': 'y'}
            self.lock.touch(mode=0o600, exist_ok=True)
            with self.subTest(library=library), self.lock.open('ab') as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                # Independent direct build must stop before validating a header
                # or creating any addon payload.
                marker = self.root / 'header-read'
                marker.unlink(missing_ok=True)
                previous = set((self.ram / 'tmp').glob('v56-exitrd.*'))
                command = ['bash', '-p', '-c', harness]
                result = subprocess.run(command, env=env, capture_output=True, timeout=5)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(marker.exists())
                self.assertEqual(set((self.ram / 'tmp').glob('v56-exitrd.*')), previous)

                fd = str(lock.fileno())
                result = subprocess.run(command, env=env | {'DS_LOCK_FD': fd, 'EXPECTED_LOCK': fd},
                                        pass_fds=(lock.fileno(),), capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(marker.exists())
            # Releasing the legacy description permits an independent direct build.
            result = subprocess.run(command, env=env, capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assert_lock_available()

    def test_direct_module_locks_before_header_validation(self):
        self.check_direct_build_blocks_prepare('pause_module_guard')

    def test_direct_module_locks_through_header_copy(self):
        self.check_direct_build_blocks_prepare('pause_module_copy')

    def test_candidate_module_reuses_actual_inherited_lock(self):
        result = self.run_cli('candidate', 'test', mode='module_build')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('CANDIDATE_VERIFIED_IN_RAM', result.stdout)
        self.assertEqual((self.ram / 'tmp/dracut.fixture/init/luks/header.img').read_bytes(),
                         (self.ram / 'header.img').read_bytes())
        self.assert_lock_available()

    def test_separate_fd_on_lock_inode_does_not_bypass_held_lock(self):
        with self.start_paused('candidate', 'test', mode='normal') as proc:
            script = ('exec 9>>' + shlex.quote(str(self.lock)) + '; export DS_LOCK_FD=9; '
                      '. ' + shlex.quote(str(self.runner)))
            result = subprocess.run(['bash', '-p', '-c', script], text=True, capture_output=True,
                                    timeout=5, env=self.env)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('Another datashur-maint operation', result.stderr)
            self.assertFalse((self.ram / 'tmp/dracut.fixture/init/luks/header.img').exists())
            (self.root / 'release').touch()
            finish_fixture(proc, timeout=5)
        self.assert_lock_available()

    def test_initial_hash_mismatch_stops_before_usb_copy(self):
        self.image.write_bytes(b'CHANGED BEFORE ACTIVATION\n')
        result = self.run_cli('activate', 'test')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('checksum', result.stderr)
        self.assertIn('datashur-maint candidate test', result.stderr)
        self.assertIn('from the delivery directory: python3 -I ./exitrd-r6.py verify test', result.stderr)
        self.assertEqual(self.active.read_bytes(), b'ORIGINAL ACTIVE IMAGE\n')
        self.assertEqual(list(self.boot.glob('.datashur-*')), [])
        self.assert_lock_available()

    def test_invalid_digest_or_recorded_path_refused(self):
        for text in ['not-a-digest  ' + str(self.image) + '\n',
                     digest(self.image.read_bytes()) + '  /unexpected/path\n']:
            with self.subTest(record=text):
                self.record.write_text(text)
                result = self.run_cli('activate', 'test')
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('Invalid candidate checksum record', result.stderr)
                self.assertEqual(list(self.boot.glob('.datashur-*')), [])

    def test_image_verification_failure_releases_lock(self):
        result = self.run_cli('activate', 'test', mode='fail_verify')
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(list(self.boot.glob('.datashur-*')), [])
        self.assert_lock_available()
        result = self.run_cli('activate', 'test')
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_finish_preserves_lock_inode_and_releases_it(self):
        self.lock.touch(mode=0o600)
        inode = self.lock.stat().st_ino
        result = self.run_cli('finish')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('RAM_WORKSPACE_UNMOUNTED', result.stdout)
        self.assertFalse(self.ram.exists())
        self.assertEqual(self.lock.stat().st_ino, inode)
        self.assertEqual(self.active.read_bytes(), b'ORIGINAL ACTIVE IMAGE\n')
        self.assert_lock_available()

    def test_lock_symlink_is_refused(self):
        target = self.root / 'target'
        target.write_text('unchanged')
        self.lock.symlink_to(target)
        result = self.run_cli('activate', 'test')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('Invalid maintenance lock file', result.stderr)
        self.assertEqual(target.read_text(), 'unchanged')




class FixtureLifecycleTests(SubreaperTestCase):

    def set_up_subreaper(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_guardian_without_pidfds_observes_exit_cancellation_and_timeout(self):
        read_end, write_end = os.pipe()
        self.addCleanup(os.close, read_end)
        self.addCleanup(os.close, write_end)
        with mock.patch.object(os, 'pidfd_open', create=True,
                               side_effect=OSError(errno.ENOSYS, 'no pidfds')):
            with subprocess.Popen([sys.executable, '-c', 'raise SystemExit(23)']) as worker:
                self.assertEqual(wait_for_worker(worker.pid, read_end, 5), 'exit')
                self.assertEqual(worker.wait(timeout=5), 23)
            with subprocess.Popen(['cat'], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL) as worker:
                self.assertEqual(wait_for_worker(worker.pid, read_end, .03), 'timeout')
                os.write(write_end, b'x')
                self.assertEqual(wait_for_worker(worker.pid, read_end, 5), 'cancel')
                worker.stdin.close()

    def test_process_observation_distinguishes_exit_from_reap(self):
        blocked = PermissionError(errno.EPERM, 'blocked')
        for mode, setting in (
                ('available', nullcontext()),
                ('open denied', mock.patch.object(os, 'pidfd_open', create=True, side_effect=blocked)),
                ('signal denied', mock.patch.object(signal, 'pidfd_send_signal', create=True, side_effect=blocked))):
            with self.subTest(mode=mode), setting, subprocess.Popen(
                    ['cat'], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL) as child:
                with watch_process(child.pid) as exited, watch_process(child.pid, reaped=True) as reaped:
                    self.assertFalse(exited())
                    self.assertFalse(reaped())
                    child.kill()
                    observed = os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
                    self.assertEqual(observed.si_status, signal.SIGKILL)
                    self.assertTrue(exited(1))
                    self.assertFalse(reaped(), 'a zombie still has a process identity')
                    self.assertEqual(child.wait(timeout=5), -signal.SIGKILL)
                    self.assertTrue(reaped(1))

    def test_unexpected_pidfd_error_is_reported(self):
        with mock.patch.object(os, 'pidfd_open', create=True,
                               side_effect=OSError(errno.EMFILE, 'file table exhausted')):
            with self.assertRaises(OSError) as raised, optional_pidfd(os.getpid()):
                pass
            self.assertEqual(raised.exception.errno, errno.EMFILE)

    def test_capture_without_pidfd_drains_both_pipes_and_waits_for_exit(self):
        command = ('import os, time; os.write(1, b"x" * 131072); os.write(2, b"y" * 131072); '
                   'os.close(1); os.close(2); time.sleep(.1); raise SystemExit(23)')
        with mock.patch.object(os, 'pidfd_open', create=True,
                               side_effect=OSError(errno.ENOSYS, 'no pidfds')):
            result = run_fixture_command([sys.executable, '-c', command], timeout=5)
        self.assertEqual(result.returncode, 23)
        self.assertEqual(result.stdout, 'x' * 131072)
        self.assertEqual(result.stderr, 'y' * 131072)

    def test_second_interrupt_during_handler_restore_keeps_first(self):
        first = KeyboardInterrupt('first')
        second = KeyboardInterrupt('during restore')
        interrupts = iter((first, second))
        def interrupt(signum, frame):
            raise next(interrupts)

        install_handler = signal.signal
        previous = install_handler(signal.SIGINT, interrupt)
        def interrupt_after_restore(signum, handler):
            saved = install_handler(signum, handler)
            if signum == signal.SIGINT and handler is interrupt:
                signal.raise_signal(signal.SIGINT)
            return saved

        try:
            with mock.patch.object(signal, 'signal', side_effect=interrupt_after_restore), \
                    self.assertRaises(KeyboardInterrupt) as caught:
                with fixture_process(['sleep', '30'], env=None) as proc:
                    signal.raise_signal(signal.SIGINT)
            self.assertIs(caught.exception, first)
            self.assertIsNone(first.__context__)
            self.assertEqual(proc.returncode, -signal.SIGKILL)
            self.assertIs(signal.getsignal(signal.SIGINT), interrupt)
        finally:
            install_handler(signal.SIGINT, previous)

    def test_stopped_guardian_cleanup_owns_detached_descendants(self):
        helper = sys.modules[SubreaperTestCase.__module__]
        for wedged in (False, True):
            with self.subTest(wedged=wedged):
                initial_children = self.direct_children()
                marker = self.root / str(wedged)
                worker = ('import os, subprocess, sys; from pathlib import Path; '
                          'child = subprocess.Popen(["sleep", "60"], start_new_session=True); '
                          'Path(sys.argv[1]).write_text(f"{os.getpid()} {child.pid}"); child.wait()')
                guard = ('import signal, sys, fork_fixture as f\n'
                         'def stuck(*args):\n    while True: signal.pause()\n'
                         'if sys.argv[1] == "True":\n'
                         '    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR1})\n'
                         '    f.select.select = stuck\n'
                         'sys.exit(f._guard_case(sys.argv[2:]))')
                proc = subprocess.Popen([sys.executable, '-B', '-c', guard, str(wedged),
                                         sys.executable, '-c', worker, str(marker)],
                                        cwd=Path(__file__).parent, stdin=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, start_new_session=True)
                try:
                    deadline = time.monotonic() + 5
                    while not marker.exists() or not marker.read_text():
                        self.assertIsNone(proc.poll())
                        self.assertLess(time.monotonic(), deadline, 'fixture did not start')
                        time.sleep(.01)
                    worker_pid, child_pid = map(int, marker.read_text().split())
                    with watch_process(worker_pid) as worker_exited, watch_process(child_pid) as descendant_exited:
                        proc.send_signal(signal.SIGSTOP)
                        helper.finish_guardian(proc, grace=.2 if wedged else 2)
                        self.assertEqual(proc.returncode, 1)
                        self.assertTrue(worker_exited(), 'guardian left the worker running')
                        self.assertTrue(descendant_exited(), 'guardian left the detached child running')
                        self.assertEqual(self.direct_children(), initial_children, 'guardian abandoned zombies')
                finally:
                    proc.stdin.close()
                    if proc.poll() is None:
                        proc.kill()
                    proc.wait(timeout=5)
                    self.cleanup_descendants()

    def test_ctrl_c_during_guardian_handoff_closes_pipe_and_reaps(self):
        child_mask = self.root / 'mask'
        original_popen = subprocess.Popen
        spawned = []
        def interrupt_after_spawn(command, **kwargs):
            probe = ('import signal, sys; from pathlib import Path; '
                     'Path(sys.argv[1]).write_text(str(sorted(signal.pthread_sigmask(signal.SIG_BLOCK, [])))); '
                     'sys.stdin.buffer.read()')
            spawned.append(original_popen([sys.executable, '-c', probe, str(child_mask)], **kwargs))
            signal.raise_signal(signal.SIGINT)
            return spawned[0]

        mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGUSR1})
        try:
            with mock.patch.object(subprocess, 'Popen', side_effect=interrupt_after_spawn), \
                    self.assertRaises(KeyboardInterrupt):
                SubreaperTestCase()._callTestMethod(self.test_ctrl_c_during_guardian_handoff_closes_pipe_and_reaps)
            self.assertTrue(spawned[0].stdin.closed, 'runner lost the guardian cancellation pipe')
            self.assertEqual(spawned[0].returncode, 0)
            self.assertEqual(child_mask.read_text(), str(sorted(mask | {signal.SIGUSR1})))
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, mask)
            if spawned:
                spawned[0].stdin.close()
                spawned[0].wait(timeout=5)

    def test_termination_of_runner_releases_paused_activation(self):
        marker = self.root / 'ready'
        runner = subprocess.Popen(
            [sys.executable, '-B', '-m', 'unittest', 'test_datashur_cli.ReviewFixTests.hold_activation_for_parent'],
            cwd=Path(__file__).parent, env=os.environ | {'TMPDIR': str(self.root), 'FIXTURE_READY': str(marker)})
        try:
            deadline = time.monotonic() + 5
            while not marker.exists():
                self.assertIsNone(runner.poll(), 'test runner exited before activation paused')
                self.assertLess(time.monotonic(), deadline, 'fixture did not announce readiness')
                time.sleep(.01)
            pid, lock_name = json.loads(marker.read_text())
            with open(lock_name, 'rb') as lock, watch_process(pid) as leader_exited:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                runner.terminate()
                self.assertEqual(runner.wait(timeout=5), -signal.SIGTERM)
                self.assertTrue(leader_exited(5), 'paused fixture outlived its runner')
                probe = subprocess.run(['flock', '-w', '5', str(lock.fileno())],
                                       pass_fds=(lock.fileno(),), timeout=7)
                self.assertEqual(probe.returncode, 0, 'orphan still holds the lock')
        finally:
            if runner.poll() is None:
                runner.kill()
            runner.wait(timeout=5)

    def test_group_cleanup_reaps_adopted_lock_holder(self):
        lock_name = self.root / 'lock'
        marker = self.root / 'entered'
        command = ['bash', '-ec', 'exec 9>"$1"; flock 9; sleep 20 & touch "$2"; wait', 'test',
                   str(lock_name), str(marker)]
        with self.assertRaises(KeyboardInterrupt):
            with fixture_process(command, env=None) as proc:
                deadline = time.monotonic() + 5
                while not marker.exists():
                    self.assertLess(time.monotonic(), deadline, 'lock holder did not start')
                    time.sleep(.01)
                with lock_name.open('rb') as lock, self.assertRaises(BlockingIOError):
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                signal.raise_signal(signal.SIGINT)
        with self.assertRaises(ChildProcessError):
            os.waitpid(-proc.pid, os.WNOHANG)
        with lock_name.open('rb') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


if __name__ == '__main__':
    unittest.main(verbosity=2)
