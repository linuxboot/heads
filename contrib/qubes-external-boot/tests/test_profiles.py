"""R5 compatibility checks using synthetic host files and private lock files."""
import contextlib
import fcntl
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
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
        self.stack.enter_context(mock.patch.object(M, 'trusted_bytes', side_effect=lambda p: self.files[str(p)]))
        self.query = self.stack.enter_context(mock.patch.object(M, 'query', side_effect=self.fake_query))

    def fake_query(self, argv):
        if argv[0] == 'findmnt':
            return IDS['DS_ROOT_UUID']
        if argv[0] == 'rpm':
            return '\n'.join(M.PACKAGES)
        raise AssertionError('Unexpected host command: ' + repr(argv))

    @contextlib.contextmanager
    def selinux_disabled(self):
        # Only acceptance fixtures model a disabled host. Keep every other path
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
        with self.assertRaises(M.IntegrationError):
            M.host_check()
        self.query.assert_not_called()

    def test_changed_other_file_rejected(self):
        self.files[next(iter(M.BASELINE_PATHS))] += b'changed'
        with self.assertRaises(M.IntegrationError):
            M.host_check()

    def test_changed_common_body_rejected(self):
        self.files[str(M.COMMON)] += b'touch /do-not-execute\n'
        with self.assertRaises(M.IntegrationError):
            M.host_check()
        self.query.assert_not_called()

    def test_uuid_syntax_duplicate_and_code_injection_rejected(self):
        source = self.files_b[str(M.COMMON)]
        field = 'DS_ROOT_UUID'
        for value in [b'$(touch /never)', b'NOT-A-UUID', b'<DS_ROOT_UUID>']:
            self.files[str(M.COMMON)] = source.replace(IDS[field].encode(), value)
            with self.subTest(value=value), self.assertRaises(M.IntegrationError):
                M.host_check()
        self.files[str(M.COMMON)] = source + f'{field}=\'{IDS[field]}\'\n'.encode()
        with self.assertRaises(M.IntegrationError):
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
        for responses in [['ffffffff-ffff-ffff-ffff-ffffffffffff'],
                          [IDS['DS_ROOT_UUID'], 'dracut-104']]:
            with self.subTest(responses=responses), mock.patch.object(M, 'query', side_effect=responses):
                with self.assertRaises(M.IntegrationError):
                    M.host_check()

    def test_non_root_refused_before_reading_files(self):
        with mock.patch.object(M.os, 'geteuid', return_value=1000):
            with self.assertRaises(M.IntegrationError):
                M.host_check()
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
            self.assertEqual(M.host_check(), 'reviewed-r6')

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
             mock.patch.object(M.resource, 'setrlimit'), mock.patch.object(M.signal, 'signal'):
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
