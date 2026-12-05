"""Inert archives and mocked host commands; no real mounts, headers or shutdown."""

from contextlib import contextmanager
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import stat
import struct
import sys
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


v = load('exitrd_candidate_verifier', 'candidate-verify.py')
b = load('candidate_test_payload_builder', 'payload-builder.py')
KERNEL = '6.18.64-1.qubes.fc41.x86_64'
SCRIPTS = {
    'shutdown': '/usr/lib/dracut/modules.d/99shutdown/shutdown.sh',
    'lib/dracut-lib.sh': '/usr/lib/dracut/modules.d/99base/dracut-lib.sh',
    'lib/dracut-dev-lib.sh': '/usr/lib/dracut/modules.d/99base/dracut-dev-lib.sh',
    'var/lib/dracut/hooks/shutdown/25-dm-shutdown.sh': '/usr/lib/dracut/modules.d/90dm/dm-shutdown.sh',
}
PROVIDER = '/usr/lib64/ossl-modules/legacy.so'


def elf():
    # A structurally valid, inert ELF header with no program headers.
    data = bytearray(64)
    data[:6] = b'\x7fELF\x02\x01'
    struct.pack_into('<H', data, 18, 62)
    struct.pack_into('<HH', data, 54, 56, 0)
    return bytes(data)


def regular(name, data, mode=0o755):
    return b.Entry(name, stat.S_IFREG | mode, data)


class Fixture:
    def __init__(self):
        self.entries = {}
        self.sources = {name: b'# reviewed inert source\n' for name in b.SOURCE_FILES}
        self.sources[PROVIDER] = elf()
        for name in b.REQUIRED:
            self.entries[name] = regular(name, elf())
            self.sources['/' + name] = elf()
        for name, source in SCRIPTS.items():
            data = b'#!/bin/sh\n# inert fixture: ' + name.encode() + b'\n'
            self.entries[name] = regular(name, data)
            self.sources[source] = data
        self.entries['lib/dracut/modules.txt'] = regular('lib/dracut/modules.txt', b'base\nshutdown\ndm\nudev-rules\n', 0o644)
        self.entries[b.EMERGENCY_POLICY] = regular(b.EMERGENCY_POLICY, b.EMERGENCY_CONTENT, 0o600)
        self.entries[PROVIDER.lstrip('/')] = regular(PROVIDER.lstrip('/'), elf())
        self.entries['log'] = b.Entry('log', stat.S_IFDIR | 0o700)
        for name in list(self.entries) + [b.METADATA]:
            for parent in Path(name).parents:
                self.entries.setdefault(str(parent), b.Entry(str(parent), stat.S_IFDIR | 0o755))
        self.metadata = {
            'schema': 1, 'purpose': 'standard-dracut-shutdown-tools-only',
            'kernel': KERNEL, 'dracut': 'dracut 103',
            'packages': ['dracut-103', 'systemd-256.17'], 'modules': sorted(b.MODULES),
            'source_sha256': {name: v.sha256(self.sources[name]) for name in (*b.SOURCE_FILES, PROVIDER)},
            'copied_elf_sha256': {'/' + name: v.sha256(e.data) for name, e in self.entries.items() if e.data.startswith(b'\x7fELF')},
            'normalized_permissions': [], 'standard_systemd_conf_sha256': None,
            'providers': [PROVIDER], 'selinux': 'Disabled',
            'proof_limit': 'Build and static verification only; no shutdown or memory-wipe proof',
        }

    def packed(self):
        entries = dict(self.entries)
        entries[b.METADATA] = regular(b.METADATA, (json.dumps(self.metadata, sort_keys=True, indent=2) + '\n').encode(), 0o600)
        sums = ''.join(v.sha256(e.data) + '  ' + name + '\n' for name, e in sorted(entries.items()) if stat.S_ISREG(e.mode))
        entries[b.CHECKSUMS] = regular(b.CHECKSUMS, sums.encode(), 0o600)
        return self.repack(entries)

    def repack(self, entries):
        blob = b.pack_newc(entries)
        metadata = dict(self.metadata, archive_sha256=v.sha256(blob), archive_bytes=len(blob),
                        regular_files=sum(stat.S_ISREG(e.mode) for e in entries.values()),
                        checksums_path=b.CHECKSUMS,
                        symlinks={n: e.data.decode('ascii') for n, e in entries.items() if stat.S_ISLNK(e.mode)})
        return blob, json.dumps(metadata).encode(), (v.sha256(blob) + '  payload.cpio\n').encode()

    @contextmanager
    def host(self):
        class FakePath:
            def __init__(self, path): self.path = str(path)
            def stat(self): return SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o755)
            def read_bytes(self): return self_sources[self.path]
            def __str__(self): return self.path
        self_sources = self.sources
        with patch.object(v, 'current_providers', return_value=[PROVIDER]), patch.object(b, 'Path', FakePath):
            yield

    def verify(self, packed=None):
        with self.host():
            return v.verify_payload(b, *(packed or self.packed()), KERNEL, source_reader=lambda path: self.sources[str(path)])


class PayloadVerificationTests(unittest.TestCase):
    def test_complete_inert_payload_matches_installed_scripts_and_elf_bytes(self):
        fixture = Fixture()
        blob, manifest, checksum = fixture.packed()
        digest, count = fixture.verify((blob, manifest, checksum))
        self.assertEqual(digest, v.sha256(blob))
        self.assertGreater(count, len(b.REQUIRED))

    def test_modified_stock_script_rejected_even_with_recomputed_all_checksums(self):
        fixture = Fixture()
        fixture.entries['shutdown'] = regular('shutdown', b'#!/bin/sh\n# changed\n')
        with self.assertRaises(b.BuildError): fixture.verify()

    def test_modified_required_elf_rejected_even_with_recomputed_all_checksums(self):
        fixture = Fixture()
        name = 'usr/sbin/cryptsetup'
        fixture.entries[name] = regular(name, elf() + b'altered')
        with self.assertRaises(b.BuildError): fixture.verify()

    def test_script_cannot_replace_required_binary(self):
        fixture = Fixture()
        fixture.entries['usr/sbin/cryptsetup'] = regular('usr/sbin/cryptsetup', b'#!/bin/sh\nexit 0\n')
        with self.assertRaisesRegex(v.VerifyError, 'ELF executable'): fixture.verify()

    def test_manifest_stale_kernel_or_hash_or_inventory_rejected(self):
        for key, value in (('kernel', 'other'), ('archive_sha256', '0' * 64),
                           ('archive_bytes', True), ('regular_files', 0), ('symlinks', {'bin/sh': 'bad'})):
            fixture = Fixture()
            blob, metadata, checksum = fixture.packed()
            manifest = json.loads(metadata)
            manifest[key] = value
            with self.subTest(key=key), self.assertRaises(v.VerifyError):
                fixture.verify((blob, json.dumps(manifest).encode(), checksum))

    def test_outer_digest_cannot_reference_another_filename_or_duplicate_entry(self):
        fixture = Fixture()
        blob, metadata, checksum = fixture.packed()
        for bad in (checksum.replace(b'payload.cpio', b'../other'), checksum + checksum, b''):
            with self.subTest(checksum=bad), self.assertRaises(v.VerifyError):
                fixture.verify((blob, metadata, bad))

    def test_checksums_require_complete_exact_coverage(self):
        fixture = Fixture()
        entries = b.parse_newc(fixture.packed()[0])
        original = entries[b.CHECKSUMS].data
        for damaged in (b'', b'\n'.join(original.splitlines()[1:]) + b'\n', original + original):
            entries[b.CHECKSUMS] = regular(b.CHECKSUMS, damaged, 0o600)
            with self.subTest(size=len(damaged)), self.assertRaisesRegex(v.VerifyError, 'checksums'):
                fixture.verify(fixture.repack(entries))

    def test_duplicate_manifest_fields_rejected(self):
        with self.assertRaisesRegex(v.VerifyError, 'Duplicate'):
            v.strict_json(b'{"schema":1,"schema":1}')

    def test_nested_manifest_mismatch_rejected(self):
        fixture = Fixture()
        blob, metadata, checksum = fixture.packed()
        manifest = json.loads(metadata)
        manifest['packages'] = ['different']
        with self.assertRaisesRegex(v.VerifyError, 'disagree'):
            fixture.verify((blob, json.dumps(manifest).encode(), checksum))

    def test_missing_elf_inventory_and_changed_installed_source_rejected(self):
        fixture = Fixture()
        fixture.metadata['copied_elf_sha256'] = {}
        with self.assertRaisesRegex(v.VerifyError, 'ELF inventory'): fixture.verify()
        fixture = Fixture()
        fixture.sources[b.SOURCE_FILES[0]] += b'changed'
        with self.assertRaisesRegex(v.VerifyError, 'source checksum'): fixture.verify()

    def test_unexpected_source_path_never_read(self):
        fixture = Fixture()
        fixture.metadata['source_sha256']['/forbidden/sensitive'] = '0' * 64
        with self.assertRaisesRegex(v.VerifyError, 'source inventory'): fixture.verify()

    def test_sensitive_payload_member_rejected_without_extraction(self):
        fixture = Fixture()
        fixture.entries['secret.key'] = regular('secret.key', b'INERT TEST ONLY')
        with self.assertRaises(b.BuildError): fixture.verify()


class CandidateBoundaryTests(unittest.TestCase):
    def test_only_one_allowlisted_member_per_lsinitrd_call(self):
        with patch.object(v, 'bounded_command', return_value=b'public') as command:
            self.assertEqual(v.extract_member(42, v.PAYLOAD), b'public')
        argv = command.call_args.args[0]
        self.assertEqual(argv, ['/usr/bin/lsinitrd', '-f', v.PAYLOAD, '/proc/self/fd/42'])
        self.assertEqual(command.call_args.kwargs['pass_fds'], (42,))
        with patch.object(v, 'bounded_command') as command:
            with self.assertRaises(v.VerifyError): v.extract_member(42, 'luks/header.img')
            command.assert_not_called()

    def test_command_output_bounded_timeout_and_nonzero(self):
        # These tiny local commands only emit inert bytes; lsinitrd is not run.
        self.assertEqual(v.bounded_command([sys.executable, '-c', 'print("inert")'], 64), b'inert\n')
        for script, timeout, message in (('print("x" * 100)', 3, 'size limit'),
                                         ('import time; time.sleep(2)', .05, 'timed out'),
                                         ('raise SystemExit(4)', 3, 'could not be read')):
            with self.subTest(script=script), self.assertRaisesRegex(v.VerifyError, message):
                v.bounded_command([sys.executable, '-c', script], 10, timeout=timeout)

    def test_signal_at_spawn_handoff_reaps_the_child(self):
        constructor = subprocess.Popen.__init__.__code__
        for signum in (signal.SIGINT, signal.SIGTERM):
            started = []
            def interrupted(sig, frame):
                raise v.VerifyError('inert interruption')
            old_handler = signal.signal(signum, interrupted)
            installed = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
            def at_handoff(frame, event, arg):
                if frame.f_code is constructor and event == 'return' and not started:
                    process = frame.f_locals['self']
                    if getattr(process, 'pid', None):
                        started.append(process)
                        os.kill(os.getpid(), signum)
                return at_handoff
            try:
                with self.subTest(signal=signum):
                    try:
                        sys.settrace(at_handoff)
                        with self.assertRaises(v.VerifyError):
                            v.bounded_command([sys.executable, '-c', 'import time; time.sleep(3)'], 64)
                    finally:
                        sys.settrace(None)
                    self.assertEqual(len(started), 1)
                    self.assertIsNotNone(started[0].poll(), 'child escaped before verifier acquired its handle')
                    self.assertEqual(installed, {sig: signal.getsignal(sig) for sig in installed})
            finally:
                sys.settrace(None)
                signal.signal(signum, old_handler)
                for process in started:
                    if process.poll() is None:
                        os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=2)
                    process.stdout.close()

    def test_spawn_preserves_child_signal_mask_and_exec_disposition(self):
        blocked = sorted(int(sig) for sig in signal.pthread_sigmask(signal.SIG_BLOCK, []))
        script = ('import json,signal; print(json.dumps({'
                  '"blocked":sorted(int(s) for s in signal.pthread_sigmask(signal.SIG_BLOCK,[])),'
                  '"term":signal.getsignal(signal.SIGTERM)}))')
        previous = signal.signal(signal.SIGTERM, lambda sig, frame: None)
        try:
            result = json.loads(v.bounded_command([sys.executable, '-c', script], 256))
        finally:
            signal.signal(signal.SIGTERM, previous)
        self.assertEqual(result, {'blocked': blocked, 'term': 0})

    def test_selector_setup_failure_reaps_started_child(self):
        # A short-lived inert child makes the old unbounded __exit__ safe to
        # reproduce: it must be killed, rather than allowed to finish normally.
        real_popen = subprocess.Popen
        for boundary in ('create', 'register', 'interrupt'):
            started = []
            def spawn(*args, **kwargs):
                process = real_popen(*args, **kwargs)
                started.append(process)
                return process
            failure = KeyboardInterrupt if boundary == 'interrupt' else OSError
            with self.subTest(boundary=boundary), patch.object(v.subprocess, 'Popen', side_effect=spawn):
                if boundary == 'create':
                    problem = patch.object(v.selectors, 'DefaultSelector', side_effect=OSError('inert selector failure'))
                else:
                    problem = patch.object(v.selectors.DefaultSelector, 'register', side_effect=failure('inert registration failure'))
                try:
                    with problem, self.assertRaises(failure):
                        v.bounded_command([sys.executable, '-c', 'import time; time.sleep(.6)'], 64)
                    self.assertEqual(started[0].poll(), -signal.SIGKILL)
                    self.assertTrue(started[0].stdout.closed)
                finally:
                    # Keep regression runs safe even against the unfixed code.
                    for process in started:
                        if process.poll() is None:
                            process.kill()
                        process.wait(timeout=2)
                        process.stdout.close()

    def test_plain_or_nested_mount_is_rejected(self):
        root = '/run/datashur-maint'
        good = '10 1 0:1 / ' + root + ' rw,nosuid,nodev - tmpfs tmpfs rw,noswap\n'
        self.assertEqual(v.mount_at(v.RAM / 'tmp', good)[0], v.RAM)
        nested = good + '11 10 0:2 / ' + root + '/tmp rw - tmpfs tmpfs rw\n'
        self.assertNotEqual(v.mount_at(v.RAM / 'tmp', nested)[0], v.RAM)
        self.assertNotIn('noswap', v.mount_at(v.RAM, good.replace(',noswap', ''))[2])

    def test_candidate_rejects_nonroot_and_wrong_path_before_reading(self):
        with patch.object(v.os, 'geteuid', return_value=1000):
            with self.assertRaisesRegex(v.VerifyError, 'root'):
                v.guard_candidate(v.RAM / ('prova-' + KERNEL + '.img'), KERNEL)
        with patch.object(v.os, 'geteuid', return_value=0):
            for path in (Path('/boot/initramfs-' + KERNEL + '.img'), Path('/tmp/prova-' + KERNEL + '.img')):
                with self.assertRaisesRegex(v.VerifyError, 'named datashur-maint'):
                    v.guard_candidate(path, KERNEL)

    def test_candidate_guard_requires_real_private_file_and_dedicated_noswap_mount(self):
        candidate = v.RAM / ('prova-' + KERNEL + '.img')
        mount = '10 1 0:1 / /run/datashur-maint rw,nodev,nosuid - tmpfs tmpfs rw,noswap\n'
        modes = {v.RAM: stat.S_IFDIR | 0o700, v.RAM / 'tmp': stat.S_IFDIR | 0o700,
                 Path('/run'): stat.S_IFDIR | 0o755, Path('/'): stat.S_IFDIR | 0o755,
                 candidate: stat.S_IFREG | 0o600}
        overrides = {}
        def fake_stat(path):
            fields = dict(st_uid=0, st_mode=modes[path], st_nlink=1, st_size=123)
            fields.update(overrides.get(path, {}))
            return SimpleNamespace(**fields)
        with patch.object(v.os, 'geteuid', return_value=0), patch.object(Path, 'lstat', fake_stat):
            v.guard_candidate(candidate, KERNEL, mount)
            for path, values in ((candidate, {'st_mode': stat.S_IFLNK | 0o777}),
                                  (candidate, {'st_mode': stat.S_IFREG | 0o644}),
                                  (candidate, {'st_nlink': 2}),
                                  (candidate, {'st_uid': 1000}),
                                  (candidate, {'st_size': v.MAX_IMAGE + 1}),
                                  (v.RAM, {'st_mode': stat.S_IFDIR | 0o755}),
                                  (v.RAM / 'tmp', {'st_mode': stat.S_IFLNK | 0o777}),
                                  (Path('/run'), {'st_mode': stat.S_IFDIR | 0o777})):
                overrides[path] = values
                with self.subTest(path=path, values=values), self.assertRaises(v.VerifyError):
                    v.guard_candidate(candidate, KERNEL, mount)
                overrides.clear()
            for bad_mount in (mount.replace(',noswap', ''), mount.replace(' - tmpfs ', ' - ext4 '),
                              mount + '11 10 0:2 / /run/datashur-maint/tmp rw - tmpfs tmpfs rw,noswap\n',
                              mount + '11 10 0:2 / ' + str(candidate) + ' rw - tmpfs tmpfs rw,noswap\n'):
                with self.subTest(mount=bad_mount), self.assertRaises(v.VerifyError):
                    v.guard_candidate(candidate, KERNEL, bad_mount)

    def test_candidate_hook_modules_and_drift_checks(self):
        fixture = Fixture()
        blob, metadata, checksum = fixture.packed()
        public = {v.PAYLOAD: blob, v.MANIFEST: metadata, v.PAYLOAD_SUM: checksum,
                  v.HOOK: b'installed boot hook', v.MODULE_LIST: b'base\ndatashur-maint\nv56-exitrd\n'}
        with tempfile.TemporaryFile() as stream:
            stream.write(b'INERT OUTER IMAGE')
            stream.flush()
            info = os.fstat(stream.fileno())
            with patch.object(v, 'guard_candidate', return_value=info), \
                    patch.object(v, 'trusted_file', return_value=b'installed boot hook'), \
                    patch.object(v, 'load_builder', return_value=b), \
                    patch.object(v.os, 'open', side_effect=lambda *args: os.dup(stream.fileno())), \
                    patch.object(v, 'extract_member', side_effect=lambda fd, name: public[name]), \
                    patch.object(v, 'verify_payload', return_value=(v.sha256(blob), 99)):
                result = v.verify_candidate(v.RAM / ('prova-' + KERNEL + '.img'), KERNEL)
                self.assertEqual(result['image_sha256'], v.sha256(b'INERT OUTER IMAGE'))
                for name, value, reason in ((v.HOOK, b'changed hook', 'boot hook'),
                                             (v.MODULE_LIST, b'base\ndatashur-maint\n', 'modules')):
                    previous = public[name]
                    public[name] = value
                    with self.assertRaisesRegex(v.VerifyError, reason):
                        v.verify_candidate(v.RAM / ('prova-' + KERNEL + '.img'), KERNEL)
                    public[name] = previous
                with patch.object(v, 'hash_fd', side_effect=['a' * 64, 'b' * 64]):
                    with self.assertRaisesRegex(v.VerifyError, 'changed during'):
                        v.verify_candidate(v.RAM / ('prova-' + KERNEL + '.img'), KERNEL)

    def test_errors_never_echo_archive_controlled_exception_text(self):
        with patch.object(v, 'verify_candidate', side_effect=b.BuildError('INERT-SECRET-MARKER')), \
                patch('sys.stderr', new_callable=io.StringIO) as stderr, \
                patch('sys.stdout', new_callable=io.StringIO) as stdout:
            self.assertEqual(v.main(['--image', '/irrelevant', '--kernel', KERNEL]), 1)
            self.assertNotIn('INERT-SECRET-MARKER', stderr.getvalue())
            self.assertEqual(stdout.getvalue(), '')

    def test_interruption_unwinds_and_restores_signal_handlers(self):
        previous = signal.getsignal(signal.SIGTERM)
        def interrupted(*args):
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        with patch.object(v, 'verify_candidate', side_effect=interrupted), \
                patch('sys.stderr', new_callable=io.StringIO) as stderr:
            self.assertEqual(v.main(['--image', '/irrelevant', '--kernel', KERNEL]), 1)
            self.assertIn('verification interrupted', stderr.getvalue())
        self.assertIs(signal.getsignal(signal.SIGTERM), previous)


if __name__ == '__main__':
    unittest.main()
