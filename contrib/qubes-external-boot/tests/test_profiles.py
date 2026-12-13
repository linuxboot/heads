"""R5 compatibility checks using synthetic host files and private lock files."""
import contextlib
import fcntl
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

BASE = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('r5_profiles', BASE / 'integrate.py')
M = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(M)
IDS = {name: f'00000000-0000-0000-0000-{i:012d}'
       for i, name in enumerate(M.UUID_NAMES, 1)}
FILES = ('payload-builder.py', 'candidate-verify.py', 'header-verify.sh',
         'stage-exitrd.sh', 'module-setup.sh')

def common(label, quote="'"):
    return ('#!/bin/bash\n# ' + label + '\n' + ''.join(
        f'{name}={quote}{value}{quote}\n' for name, value in IDS.items())).encode()

def profile(label, source):
    others = {name: (label + name).encode() for name in M.BASELINE_PATHS}
    result = {'name': label, 'common_sha256': M.sha(M.normalize_common(source)[0]),
              'files': {name: M.sha(data) for name, data in others.items()}}
    return result, {str(M.COMMON): source, **others}

class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.a, self.files_a = profile('original', common('original'))
        self.b, self.files_b = profile('reviewed', common('reviewed'))
        self.files = dict(self.files_b)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(mock.patch.object(M, 'BASELINE_PROFILES', [self.a, self.b]))
        self.stack.enter_context(mock.patch.object(M.os, 'geteuid', return_value=0))
        self.trusted_bytes = self.stack.enter_context(
            mock.patch.object(M, 'trusted_bytes', side_effect=lambda p: self.files[str(p)]))
        self.query = self.stack.enter_context(mock.patch.object(M, 'query', side_effect=self.fake_query))

    def fake_query(self, argv):
        if argv[0] == 'findmnt':
            return IDS['DS_ROOT_UUID']
        if argv[0] == 'rpm':
            return '\n'.join(M.PACKAGES)
        raise AssertionError('Unexpected host command: ' + repr(argv))

    @contextlib.contextmanager
    def selinux_disabled(self):
        # Isolate tests of other checks from host policy. Keep every other path
        # probe real, and retain the production refusal when SELinux is enabled.
        original_exists = Path.exists
        def exists(path):
            return False if str(path) == '/sys/fs/selinux/enforce' else original_exists(path)
        with mock.patch.object(Path, 'exists', exists):
            yield

    def test_enabled_selinux_is_rejected(self):
        original_exists = Path.exists
        def exists(path):
            return True if str(path) == '/sys/fs/selinux/enforce' else original_exists(path)
        with mock.patch.object(Path, 'exists', exists), self.assertRaisesRegex(M.IntegrationError, 'SELinux'):
            M.host_check()

    def test_both_complete_profiles_accepted(self):
        for expected, files in [('original', self.files_a), ('reviewed', self.files_b)]:
            self.files = dict(files)
            with self.selinux_disabled():
                self.assertEqual(M.host_check(), expected)

    def test_mixed_profile_rejected_before_host_commands(self):
        self.files[str(M.COMMON)] = self.files_a[str(M.COMMON)]
        with self.selinux_disabled(), self.assertRaisesRegex(M.IntegrationError, 'complete reviewed profile'):
            M.host_check()
        self.query.assert_not_called()

    def test_changed_other_file_rejected(self):
        self.files[next(iter(M.BASELINE_PATHS))] += b'changed'
        with self.selinux_disabled(), self.assertRaisesRegex(M.IntegrationError, 'complete reviewed profile'):
            M.host_check()
        self.query.assert_not_called()

    def test_changed_common_body_rejected(self):
        self.files[str(M.COMMON)] += b'touch /do-not-execute\n'
        with self.selinux_disabled(), self.assertRaisesRegex(M.IntegrationError, 'complete reviewed profile'):
            M.host_check()
        self.query.assert_not_called()

    def test_uuid_syntax_duplicate_and_code_injection_rejected(self):
        source = self.files_b[str(M.COMMON)]
        field = 'DS_ROOT_UUID'
        for value in [b'$(touch /never)', b'NOT-A-UUID', b'<DS_ROOT_UUID>']:
            self.files[str(M.COMMON)] = source.replace(IDS[field].encode(), value)
            with self.subTest(value=value), self.selinux_disabled(), \
                    self.assertRaisesRegex(M.IntegrationError, 'DS_ROOT_UUID must be a literal lowercase UUID'):
                M.host_check()
        self.files[str(M.COMMON)] = source + f'{field}=\'{IDS[field]}\'\n'.encode()
        with self.selinux_disabled(), self.assertRaisesRegex(M.IntegrationError, 'exactly one literal DS_ROOT_UUID'):
            M.host_check()
        self.query.assert_not_called()

    def test_only_uuid_assignments_are_normalized(self):
        for quote in ["'", '"', '']:
            normalized, identifiers = M.normalize_common(common('reviewed', quote))
            self.assertEqual(identifiers, IDS)
            self.assertEqual(M.sha(normalized), self.b['common_sha256'])
        changed = common('reviewed').replace(IDS['DS_BOOT_UUID'].encode(), b'ffffffff-ffff-ffff-ffff-ffffffffffff')
        self.assertEqual(M.normalize_common(changed)[0], M.normalize_common(common('reviewed'))[0])

    def test_wrong_root_or_versions_rejected(self):
        for responses, diagnostic in (
            (['ffffffff-ffff-ffff-ffff-ffffffffffff'], '^The expected root filesystem was not confirmed\\.$'),
            ([IDS['DS_ROOT_UUID'], 'dracut-104'], '^Packages differ from the reviewed integration versions\\.$'),
        ):
            with self.subTest(responses=responses), self.selinux_disabled(), \
                    mock.patch.object(M, 'query', side_effect=responses):
                with self.assertRaisesRegex(M.IntegrationError, diagnostic):
                    M.host_check()

    def test_non_root_refused_before_reading_files(self):
        with mock.patch.object(M.os, 'geteuid', return_value=1000):
            with self.assertRaisesRegex(M.IntegrationError, 'Run with sudo'):
                M.host_check()
        self.trusted_bytes.assert_not_called()
        self.query.assert_not_called()

    def test_generated_current_profile_matches_actual_shipped_sources(self):
        data = (BASE / 'datashur/common.sh').read_bytes()
        for name, value in IDS.items():
            data = data.replace(f'<{name}>'.encode(), value.encode())
        files = {str(M.COMMON): data}
        names = {'/usr/local/sbin/datashur-maint': 'datashur-maint',
                 '/usr/lib/dracut/modules.d/99datashur-maint/module-setup.sh': 'module-setup.sh',
                 '/etc/dracut.conf.d/99-datashur-maint.conf': '99-datashur-maint.conf'}
        files.update({path: (BASE / 'datashur' / name).read_bytes() for path, name in names.items()})
        self.files = files
        with self.selinux_disabled(), mock.patch.object(M, 'BASELINE_PROFILES', json.loads((BASE / 'baseline-profiles.json').read_text())):
            self.assertEqual(M.host_check(), 'reviewed-r6-hardened')

    def test_historical_r6_template_still_matches_its_preserved_profile(self):
        historical = (BASE / 'historical-r6-common.sh').read_bytes()
        self.assertEqual(hashlib.sha256(historical).hexdigest(),
                         'c06ba33328f0cfb378735597a43b0ec259c0c36425ca776072f476a9e91b63f1')
        for name, value in IDS.items():
            historical = historical.replace(f'<{name}>'.encode(), value.encode())
        previous = next(p for p in json.loads((BASE / 'baseline-profiles.json').read_text())
                        if p['name'] == 'reviewed-r6')
        self.assertEqual(M.sha(M.normalize_common(historical)[0]), previous['common_sha256'])

class StateAndLockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='r5-inert-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        for name, value in {'LIB': self.root / 'lib', 'MOD': self.root / 'mod',
                            'AUTO': self.root / 'auto', 'RAM': self.root / 'ram',
                            'FILES': {name: '# inert ' + name for name in FILES},
                            'LOCK_PATHS': (self.root / 'maintenance.lock', self.root / 'legacy.lock')}.items():
            self.stack.enter_context(mock.patch.object(M, name, value))
        self.stack.enter_context(mock.patch.object(M, 'trusted_parents'))
        self.stack.enter_context(mock.patch.object(M, 'trusted_bytes', side_effect=lambda p: p.read_bytes()))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))

    def fake_root_stat(self, fd):
        info = self.real_fstat(fd)
        return SimpleNamespace(st_mode=info.st_mode, st_uid=0, st_nlink=info.st_nlink)

    def lock_context(self):
        self.real_fstat = os.fstat
        return mock.patch.object(M.os, 'fstat', side_effect=self.fake_root_stat)

    def test_enabled_identical_install_is_a_noop(self):
        M.install()
        M.AUTO.write_bytes(M.AUTO_CONFIG)
        before = {p: (p.read_bytes(), p.stat().st_ino) for p in M.targets()}
        with mock.patch.object(M, 'atomic_new', side_effect=AssertionError('Must not write')):
            M.install()
        self.assertEqual(M.component_state(), 'installed-enabled')
        self.assertEqual(before, {p: (p.read_bytes(), p.stat().st_ino) for p in M.targets()})

    def test_enabled_incomplete_install_is_not_repaired(self):
        M.install()
        M.AUTO.write_bytes(M.AUTO_CONFIG)
        missing = next(iter(M.targets()))
        missing.unlink()
        with mock.patch.object(M, 'atomic_new', side_effect=AssertionError('Must not write')):
            with self.assertRaises(M.IntegrationError):
                M.install()
        self.assertFalse(missing.exists())

    def test_enabled_foreign_auto_config_is_rejected(self):
        M.install()
        M.AUTO.write_bytes(M.AUTO_CONFIG + b'# changed\n')
        with self.assertRaises(M.IntegrationError):
            M.install()

    def test_check_does_not_acquire_locks_or_install(self):
        with mock.patch.object(M.sys, 'argv', ['exitrd-r5.py', 'check']), \
             mock.patch.object(M, 'host_check', return_value='reviewed-public'), \
             mock.patch.object(M, 'acquired_locks', side_effect=AssertionError('No locks during check')), \
             mock.patch.object(M.resource, 'setrlimit'), mock.patch.object(M.signal, 'signal'), \
             mock.patch.object(M.os, 'umask'):
            self.assertEqual(M.main(), 0)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_both_locks_exclude_other_openers_and_survive_release(self):
        with self.lock_context():
            with M.acquired_locks():
                inodes = [p.stat().st_ino for p in M.LOCK_PATHS]
                for path in M.LOCK_PATHS:
                    with path.open('a') as stream:
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertEqual(inodes, [p.stat().st_ino for p in M.LOCK_PATHS])
            with M.acquired_locks():
                pass

    def test_closed_standard_streams_are_not_used_as_lock_descriptors(self):
        # Close stdio in a disposable interpreter. The lock must survive exec
        # alongside redirected pipes, and neither lock may occupy stdio.
        probe = """
import os, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import integrate as core
core.LOCK_PATHS = tuple(map(Path, sys.argv[2:]))
core.trusted_parents = lambda path: None
core.validate_lock = lambda path, fd: None
diagnostic = os.dup(2)
os.closerange(0, 3)
try:
    with core.acquired_locks() as fd:
        assert fd >= 3 and not os.get_inheritable(fd), 'invalid lock descriptor'
        assert all(not Path(f'/proc/self/fd/{i}').is_symlink() for i in range(3)), 'lock occupying stdio'
        out = core.query(['/bin/cat', f'/proc/self/fd/{fd}'], maintenance_lock_fd=fd)
        assert out.strip() == core.PRIVATE_LOCK_MARKER.decode().strip(), 'missing child lock'
finally:
    os.dup2(diagnostic, 2)
    os.close(diagnostic)
"""
        result = subprocess.run([sys.executable, '-I', '-B', '-c', probe, BASE, *M.LOCK_PATHS],
                                stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_public_lock_is_refused_and_a_clean_boot_recreates_it_privately(self):
        path = M.LOCK_PATHS[0]
        path.write_bytes(b'preserved')
        path.chmod(0o644)
        inode = path.stat().st_ino
        with self.lock_context():
            with self.assertRaisesRegex(M.IntegrationError, 'reboot'), M.acquired_locks():
                self.fail('accepted public maintenance lock')
            self.assertEqual((path.stat().st_ino, stat.S_IMODE(path.stat().st_mode), path.read_bytes()),
                             (inode, 0o644, b'preserved'))
            # Substitute a fresh /run, leaving the legacy file intact.
            clean = self.root / 'next-boot'
            clean.mkdir()
            with mock.patch.object(M, 'LOCK_PATHS', tuple(clean / p.name for p in M.LOCK_PATHS)):
                with M.acquired_locks() as fd:
                    self.assertEqual(stat.S_IMODE(self.real_fstat(fd).st_mode), 0o600)

    def test_exclusive_creator_marks_inode_and_reuses_it_without_leases(self):
        path = M.LOCK_PATHS[0]
        with self.lock_context(), mock.patch.object(M.subprocess, 'run', side_effect=AssertionError('unexpected lease')):
            with M.acquired_locks():
                self.assertEqual(path.read_bytes(), M.PRIVATE_LOCK_MARKER)
            with path.open('rb'), M.acquired_locks():
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_preexisting_reader_on_previously_public_inode_blocks_only_until_close(self):
        path = M.LOCK_PATHS[0]
        path.touch(mode=0o644)
        with self.lock_context():
            with path.open('rb'):
                path.chmod(0o600)
                with self.assertRaisesRegex(M.IntegrationError, 'private maintenance lock'), M.acquired_locks():
                    self.fail('accepted a stale, independently opened description')
            with M.acquired_locks():
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_invalid_lock_metadata_remains_rejected(self):
        maintenance, integration = M.LOCK_PATHS
        for path in M.LOCK_PATHS:
            path.touch(mode=0o600)
        with self.lock_context():
            integration.chmod(0o644)
            with self.assertRaisesRegex(M.IntegrationError, 'Invalid coordination file'), M.acquired_locks():
                self.fail('accepted public integration lock')
            integration.chmod(0o600)
            for mode in (0o664, 0o666, 0o4644):
                maintenance.chmod(mode)
                with self.subTest(mode=mode), self.assertRaisesRegex(M.IntegrationError, 'Invalid coordination file'), \
                        M.acquired_locks():
                    self.fail('accepted unsafe mode')
            maintenance.chmod(0o600)
            foreign = SimpleNamespace(st_mode=maintenance.stat().st_mode, st_uid=1000, st_nlink=1)
            with mock.patch.object(os, 'fstat', return_value=foreign), \
                    self.assertRaisesRegex(M.IntegrationError, 'Invalid coordination file'), M.acquired_locks():
                self.fail('accepted foreign-owned lock')
            os.link(maintenance, self.root / 'other-name')
            with self.assertRaisesRegex(M.IntegrationError, 'Invalid coordination file'), M.acquired_locks():
                self.fail('accepted hard-linked lock')

    def test_occupied_legacy_lock_releases_first_lock(self):
        with M.LOCK_PATHS[1].open('a') as other:
            os.chmod(M.LOCK_PATHS[1], 0o600)
            fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.lock_context():
                with self.assertRaises(M.IntegrationError):
                    with M.acquired_locks():
                        self.fail('Must not enter')
            with M.LOCK_PATHS[0].open('a') as first:
                fcntl.flock(first, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_lock_symlink_rejected_without_writing_target(self):
        target = self.root / 'unrelated'
        target.write_text('keep')
        M.LOCK_PATHS[0].symlink_to(target)
        with self.lock_context():
            with self.assertRaises(OSError):
                with M.acquired_locks():
                    self.fail('Must not enter')
        self.assertEqual(target.read_text(), 'keep')

if __name__ == '__main__':
    unittest.main(verbosity=2)
