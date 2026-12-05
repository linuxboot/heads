#!/usr/bin/env python3
"""Exercise the shipped maintenance CLI with dummy files, mounts and headers.

Only the common.sh import, /boot cwd and lock pathname are redirected in
the CLI fixture. Real flock, SHA-256, cat, cmp and rename operate inside a
TemporaryDirectory. No host mount, block device, dracut or updater is used.
"""
from pathlib import Path
import hashlib
import os
import shlex
import subprocess
import tempfile
import time
import unittest

BASE = Path(__file__).resolve().parents[1]
CLI_SOURCE = (BASE / 'datashur/datashur-maint').read_text()


def digest(data):
    return hashlib.sha256(data).hexdigest()


class ReviewFixTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='datashur-review-test-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ram = self.root / 'ram'
        self.boot = self.root / 'boot'
        self.ram.mkdir()
        (self.ram / 'tmp').mkdir()
        self.boot.mkdir()
        self.lock = self.root / 'datashur-maint.lock'
        self.image = self.ram / 'prova-test.img'
        self.record = self.ram / 'verified-test.sha256'
        self.active = self.boot / 'initramfs-test.img'
        self.image.write_bytes(b'NEW VERIFIED IMAGE\n')
        self.active.write_bytes(b'ORIGINAL ACTIVE IMAGE\n')
        self.record.write_text(f'{digest(self.image.read_bytes())}  {self.image}\n')
        (self.ram / 'header.img').write_text('DUMMY HEADER\n')
        self.env = os.environ.copy()
        self.env.update(TEST_ROOT=str(self.root), TEST_MODE='normal')
        common = self.root / 'common.sh'
        common.write_text(r'''
DS_RAM="$TEST_ROOT/ram"
ds_error() { printf 'DATASHUR: %s\n' "$*" >&2; return 1; }
ds_host() { return 0; }
ds_boot() { return 0; }
ds_swap() { return 0; }
ds_ram() { return 0; }
ds_crypttab() { return 0; }
ds_kernel() { return 0; }
ds_fresh_header() { return 0; }
ds_header_device() { printf 'unexpected header access\n' >&2; return 99; }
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
    elif [[ $1 == -m ]]; then
        printf '%s\n' crypt systemd-cryptsetup i18n qubes-pciback datashur-maint
    else
        return 98
    fi
}
dracut() {
    : > "$TEST_ROOT/dracut-called"
    : > "$TEST_ROOT/entered"
    while [[ ! -e $TEST_ROOT/release ]]; do sleep 0.02; done
    return 17
}
sync() { return 0; }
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

    def run_cli(self, *args, mode='normal'):
        return subprocess.run(['bash', str(self.script), *args], text=True,
                              capture_output=True, timeout=10,
                              env=self.env | {'TEST_MODE': mode})

    def start_paused(self, *args, mode):
        proc = subprocess.Popen(['bash', str(self.script), *args], text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=self.env | {'TEST_MODE': mode})

        def cleanup():
            (self.root / 'release').touch()
            try:
                proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
        self.addCleanup(cleanup)
        deadline = time.monotonic() + 5
        while not (self.root / 'entered').exists():
            if proc.poll() is not None:
                self.fail(f'Process exited before pause: {proc.communicate()}')
            if time.monotonic() > deadline:
                self.fail('Timed out waiting for fixture pause')
            time.sleep(0.02)
        return proc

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
        self.assertEqual(self.active.read_bytes(), expected)
        self.assertEqual(self.active.stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(self.boot.glob('.datashur-*')), [])
        self.assert_lock_available()

    def test_all_other_operations_refused_during_activation(self):
        proc = self.start_paused('activate', 'test', mode='pause_verify')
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
        stdout, stderr = proc.communicate(timeout=5)
        self.assertEqual(proc.returncode, 0, stderr)
        self.assertIn('IMAGE_ACTIVE_ON_USB', stdout)

    def test_build_holds_lock_until_dracut_finishes(self):
        proc = self.start_paused('candidate', 'test', mode='normal')
        self.assertTrue((self.root / 'dracut-called').exists())
        for args in [('activate', 'test'), ('finish',)]:
            result = self.run_cli(*args)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('Another datashur-maint operation', result.stderr)
        (self.root / 'release').touch()
        proc.communicate(timeout=5)
        self.assertNotEqual(proc.returncode, 0)  # Mock dracut fails deliberately.
        self.assertFalse(self.record.exists())
        self.assert_lock_available()

    def test_replaced_source_and_record_cannot_change_active_image(self):
        before = self.active.read_bytes()
        result = self.run_cli('activate', 'test', mode='replace_source')
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('IMAGE_ACTIVE_ON_USB', result.stdout)
        self.assertEqual(self.active.read_bytes(), before)
        copies = list(self.boot.glob('.datashur-*'))
        self.assertEqual(len(copies), 1)
        self.assertEqual(copies[0].read_bytes(), self.image.read_bytes())
        self.assertNotEqual(copies[0].read_bytes(), b'NEW VERIFIED IMAGE\n')
        self.assert_lock_available()


    def test_initial_hash_mismatch_stops_before_usb_copy(self):
        self.image.write_bytes(b'CHANGED BEFORE ACTIVATION\n')
        result = self.run_cli('activate', 'test')
        self.assertNotEqual(result.returncode, 0)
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
        self.lock.touch()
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




if __name__ == '__main__':
    unittest.main(verbosity=2)
