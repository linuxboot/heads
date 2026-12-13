"""Migration tests use inert source files, real replacements and real flock."""
import base64
import contextlib
import errno
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

if __package__:
    from .fork_fixture import fixture_inode_flags
else:
    from fork_fixture import fixture_inode_flags

BASE = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('local_update_under_test', BASE / 'local-update.py')
M = importlib.util.module_from_spec(SPEC) if SPEC and SPEC.loader and (BASE / 'local-update.py').exists() else None
if M is not None:
    SPEC.loader.exec_module(M)

UUIDS = {'DS_BOOT_UUID': '11111111-1111-1111-1111-111111111111',
         'DS_ROOT_UUID': '22222222-2222-2222-2222-222222222222',
         'DS_DATA_PARTUUID': '33333333-3333-3333-3333-333333333333',
         'DS_HEADER_PARTUUID': '44444444-4444-4444-4444-444444444444'}

def digest(data):
    return hashlib.sha256(data).hexdigest()


class LocalUpdateTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(M, 'The narrow local updater is not implemented')
        self.tmp = tempfile.TemporaryDirectory(prefix='v56-inert-migration-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(fixture_inode_flags(self.root))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        ds = {name: self.root / 'datashur' / name for name in
              ('common.sh', 'datashur-maint', 'module-setup.sh', '99-datashur-maint.conf')}
        ds['module-setup.sh'] = self.root / '99datashur-maint' / 'module-setup.sh'
        self.ds = ds
        self.proc = self.root / 'proc'
        (self.proc / 'self').mkdir(parents=True)
        (self.proc / 'self' / 'mountinfo').write_text('')
        for name, value in {'LIB': self.root / 'exitrd-lib', 'MOD': self.root / 'exitrd-mod',
                            'AUTO': self.root / 'autoconf', 'RAM': self.root / 'ram workspace',
                            'COMMON': ds['common.sh'],
                            'BASELINE_PATHS': frozenset(str(p) for n, p in ds.items() if n != 'common.sh'),
                            'LOCK_PATHS': (self.root / 'maint.lock', self.root / 'exitrd.lock')}.items():
            self.stack.enter_context(mock.patch.object(M.core, name, value))
        self.stack.enter_context(mock.patch.object(M, 'DS_TARGETS', ds))
        self.stack.enter_context(mock.patch.object(M, 'BACKUP_ROOT', self.root / 'backups'))
        self.stack.enter_context(mock.patch.object(M, 'ARCHIVE_ROOT', self.root / 'archived-backups', create=True))
        self.stack.enter_context(mock.patch.object(M, 'PROC', self.proc))
        self.stack.enter_context(mock.patch.object(M, '__file__', str(self.root / 'inert-delivery/v56-maint-r6.py')))
        # All other PIDs live only in this synthetic proc tree.
        self.fixture_pid = os.getpid() + 1
        self.proc_entry(os.getpid(), 0, [b'/usr/bin/python3', b'-I', b'/root/v56-maint-r6.py'])
        # Only ownership is unavailable here. Keep regular-file, mode and link
        # checks real in the replacement and backup functions.
        self.stack.enter_context(mock.patch.object(M.core, 'trusted_parents'))
        self.stack.enter_context(mock.patch.object(M.core, 'trusted_bytes', side_effect=self.read_inert))
        self.stack.enter_context(mock.patch.object(M.core.os, 'geteuid', return_value=0))
        real_fstat = os.fstat
        def root_owned(fd):
            info = real_fstat(fd)
            fields = {n: getattr(info, n) for n in dir(info) if n.startswith('st_')}
            fields['st_uid'] = 0
            return SimpleNamespace(**fields)
        self.stack.enter_context(mock.patch.object(M.core.os, 'fstat', side_effect=root_owned))
        self.stack.enter_context(mock.patch.object(M.core, 'query', side_effect=self.query))
        self.stack.enter_context(mock.patch.object(M, 'require_private', side_effect=self.private_inert))
        # Model the supported host independently of the machine running tests.
        # Every filesystem probe except this external SELinux marker stays real.
        original_exists = Path.exists
        def exists(path):
            return False if str(path) == '/sys/fs/selinux/enforce' else original_exists(path)
        self.stack.enter_context(mock.patch.object(Path, 'exists', exists))
        self.exitrd = {name: '# fixed inert ' + name + '\n' for name in
                       ('payload-builder.py', 'candidate-verify.py', 'header-verify.sh', 'stage-exitrd.sh', 'module-setup.sh')}
        self.stack.enter_context(mock.patch.object(M.core, 'FILES', self.exitrd))
        self.old_exitrd = {p: ('# old inert ' + p.name + '\n').encode() for p in M.core.targets()}
        self.stack.enter_context(mock.patch.object(M, 'OLD_EXITRD_HASHES',
                                                   {p.name: digest(b) for p, b in self.old_exitrd.items()}))
        self.previous_exitrd = {p: ('# previous R6 inert ' + p.name + '\n').encode() for p in M.core.targets()}
        self.stack.enter_context(mock.patch.object(M, 'PREVIOUS_EXITRD_HASHES',
                                                   {p.name: digest(b) for p, b in self.previous_exitrd.items()}, create=True))
        placeholders = ''.join(f"{n}='<{n}>'\n" for n in UUIDS)
        self.versions = {}
        for profile, tag in [('original-v56', 'old'), ('reviewed-public', 'public'),
                             ('reviewed-r6', 'previous'), ('reviewed-r6-hardened', 'fixed')]:
            sources = {n: '# inert ' + tag + ' ' + n + '\n' for n in ds}
            sources['common.sh'] = placeholders + '# inert ' + tag + '\n'
            self.versions[profile] = {ds[n]: self.instantiate(s) for n, s in sources.items()}
            if tag == 'fixed':
                self.stack.enter_context(mock.patch.object(M, 'DATASHUR_FILES', sources))
            if tag == 'previous':
                self.stack.enter_context(mock.patch.object(M, 'PREVIOUS_COMMON', sources['common.sh'], create=True))
        self.versions['published-f8f745e'] = self.versions['reviewed-r6-hardened'] | {
            ds['datashur-maint']: b'# published f8f745e maintenance CLI\n',
            ds['module-setup.sh']: b'# published f8f745e datashur module\n',
        }
        self.versions['published-r36'] = self.versions['published-f8f745e'] | {
            ds['datashur-maint']: b'# published R36 maintenance CLI\n',
        }
        profiles = []
        for name, files in self.versions.items():
            norm, _ = M.core.normalize_common(files[ds['common.sh']])
            profiles.append({'name': name, 'common_sha256': digest(norm),
                             'files': {str(p): digest(b) for p, b in files.items() if p != ds['common.sh']}})
        self.stack.enter_context(mock.patch.object(M.core, 'BASELINE_PROFILES', profiles))
        self.install_fixture('original-v56')
        self.backup = M.BACKUP_ROOT / 'inert-test'

    def proc_entry(self, pid, parent, argv, comm='python3', start='123', state='R'):
        directory = self.proc / str(pid)
        directory.mkdir(exist_ok=True)
        (directory / 'stat').write_text(f'{pid} ({comm}) {state} {parent} ' + '0 ' * 17 + start + '\n')
        (directory / 'comm').write_text(comm + '\n')
        (directory / 'cmdline').write_bytes(b'\0'.join(argv) + b'\0')
        executable = directory / 'exe'
        executable.unlink(missing_ok=True)
        executable.symlink_to('/usr/bin/' + comm)
        return directory

    def test_own_sudo_ancestors_are_accepted_but_other_invocation_is_refused(self):
        sudo_pid, shell_pid, other_pid = range(self.fixture_pid, self.fixture_pid + 3)
        self.proc_entry(os.getpid(), sudo_pid, [b'python3', b'-I', b'/root/v56-maint-r6.py'])
        self.proc_entry(sudo_pid, shell_pid, [b'sudo', b'python3', b'-I', b'/root/v56-maint-r6.py'], comm='sudo')
        self.proc_entry(shell_pid, 0, [b'bash'], comm='bash')
        self.assertEqual(set(M.ancestors()), {os.getpid(), sudo_pid, shell_pid})
        M.idle()
        other = self.proc_entry(other_pid, shell_pid, [b'sudo', b'python3', b'-I', b'/root/v56-maint-r6.py'], comm='sudo')
        with self.assertRaises(M.core.IntegrationError):
            M.idle()
        for p in other.iterdir():
            p.unlink()
        other.rmdir()
        M.apply(self.backup)
        M.rollback(self.backup)

    def test_actual_dracut_or_dnf_ancestor_still_blocks_apply(self):
        self.proc_entry(os.getpid(), self.fixture_pid, [b'/usr/bin/python3', b'-I', b'/root/v56-maint-r6.py'])
        for argv, comm in (([b'bash', b'/usr/bin/dracut'], 'bash'),
                           ([b'python3', b'/usr/bin/dnf'], 'python3'),
                           ([b'python3', b'/usr/bin/dnf-3'], 'python3')):
            with self.subTest(argv=argv):
                self.proc_entry(self.fixture_pid, 0, argv, comm=comm)
                before = self.snapshot()
                with self.assertRaises(M.core.IntegrationError):
                    M.apply(self.backup)
                self.assertEqual(before, self.snapshot())
                self.assertFalse(self.backup.exists())

    def test_ancestor_with_sudo_arguments_but_other_executable_is_not_exempt(self):
        self.proc_entry(os.getpid(), self.fixture_pid, [b'/usr/bin/python3', b'-I', b'/root/v56-maint-r6.py'])
        wrapper = self.proc_entry(self.fixture_pid, 0, [b'sudo', b'python3', b'-I', b'/root/v56-maint-r6.py'], comm='sudo')
        (wrapper / 'exe').unlink()
        (wrapper / 'exe').symlink_to('/usr/bin/bash')
        with self.assertRaises(M.core.IntegrationError):
            M.idle()

    def mount_fixture_workspace(self):
        mountinfo = self.proc / 'self/mountinfo'
        escapes = str.maketrans({' ': r'\040', '\t': r'\011', '\n': r'\012', '\\': r'\134'})
        mountinfo.write_text(f'1 2 0:3 / {str(M.core.RAM).translate(escapes)} rw - tmpfs tmpfs rw\n')
        return mountinfo

    def populate_fixture_workspace(self):
        inert = M.core.RAM / 'inert-maintenance-data'
        inert.write_bytes(b'preserve the existing in-memory maintenance data')
        mountinfo = self.mount_fixture_workspace()
        return inert, inert.read_bytes(), mountinfo, mountinfo.read_bytes()

    def test_prepare_race_recovers_code_without_touching_populated_mounted_ram(self):
        before = self.snapshot()
        real = M.replace_file
        workspace = None
        def prepare_finishes(path, data, mode, **kwargs):
            nonlocal workspace
            result = real(path, data, mode, **kwargs)
            if path == M.core.MOD / 'module-setup.sh' and data == M.GATE and workspace is None:
                workspace = self.populate_fixture_workspace()
            return result
        with mock.patch.object(M, 'replace_file', side_effect=prepare_finishes):
            with self.assertRaises(M.core.IntegrationError):
                M.apply(self.backup)
        self.assertEqual(before, self.snapshot())
        inert, content, mountinfo, mounts = workspace
        self.assertEqual(inert.read_bytes(), content)
        self.assertEqual(mountinfo.read_bytes(), mounts)
        self.assertEqual(json.loads((self.backup / 'manifest.json').read_bytes())['state'], 'rolled-back')
        M.rollback(self.backup)
        self.assertEqual(inert.read_bytes(), content)
        self.assertEqual(mountinfo.read_bytes(), mounts)

    def test_explicit_interrupted_recovery_allows_ram_but_refuses_active_process(self):
        before = self.snapshot()
        real = M.replace_file
        class PowerLoss(BaseException):
            pass
        def killed_after_gates(path, data, mode, **kwargs):
            result = real(path, data, mode, **kwargs)
            if path == M.core.MOD / 'module-setup.sh' and data == M.GATE:
                raise PowerLoss()
            return result
        with mock.patch.object(M, 'replace_file', side_effect=killed_after_gates):
            with self.assertRaises(PowerLoss):
                M.apply(self.backup)
        inert, content, mountinfo, mounts = self.populate_fixture_workspace()
        active = self.proc_entry(self.fixture_pid, 0, [b'bash', b'/usr/local/sbin/datashur-maint', b'prepare'], comm='bash')
        gated = self.snapshot()
        with self.assertRaises(M.core.IntegrationError):
            M.rollback(self.backup)
        self.assertEqual(gated, self.snapshot())
        for p in active.iterdir():
            p.unlink()
        active.rmdir()
        M.rollback(self.backup)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(inert.read_bytes(), content)
        self.assertEqual(mountinfo.read_bytes(), mounts)

    def test_python_optimization_flag_still_detects_old_installer(self):
        self.proc_entry(self.fixture_pid, 0, [b'python3', b'-O', b'/root/exitrd-r4.py'])
        with self.assertRaises(M.core.IntegrationError):
            M.idle()

    def test_noncommand_filename_argument_is_not_a_busy_process(self):
        self.proc_entry(self.fixture_pid, 0, [b'/usr/bin/cat', b'/root/v56-maint-r6.py'], comm='cat')
        M.idle()

    def test_non_utf8_comm_does_not_block_unrelated_process(self):
        process = self.proc_entry(self.fixture_pid, 0, [b'/usr/bin/sleep', b'1'], comm='sleep')
        (process / 'comm').write_bytes(b'worker-\xff\n')
        M.idle()

    def test_non_utf8_comm_does_not_hide_busy_command(self):
        process = self.proc_entry(self.fixture_pid, 0, [b'/usr/bin/python3', b'/usr/bin/dnf'])
        (process / 'comm').write_bytes(b'worker-\xff\n')
        with self.assertRaisesRegex(M.core.IntegrationError, 'active'):
            M.idle()

    def test_non_utf8_ancestor_name_preserves_process_identity(self):
        self.proc_entry(os.getpid(), self.fixture_pid, [b'python3', b'-I', b'/root/v56-maint-r6.py'])
        process = self.proc_entry(self.fixture_pid, 0, [b'bash'], comm='bash', start='456')
        (process / 'stat').write_bytes(str(self.fixture_pid).encode() + b' (shell-\xff) R 0 ' + b'0 ' * 17 + b'456\n')
        self.assertEqual(M.process_identity(self.fixture_pid), (0, '456'))
        M.idle()

    def test_malformed_process_identity_is_still_refused(self):
        process = self.proc_entry(self.fixture_pid, 0, [b'bash'], comm='bash')
        for fields in (b'R 0', b'R invalid ' + b'0 ' * 17 + b'456',
                       b'R 0 ' + b'0 ' * 17 + b'invalid'):
            with self.subTest(fields=fields):
                (process / 'stat').write_bytes(str(self.fixture_pid).encode() + b' (shell) ' + fields + b'\n')
                with self.assertRaises(M.core.IntegrationError):
                    M.process_identity(self.fixture_pid)

    def test_zombie_build_does_not_block_recovery(self):
        original = self.snapshot()
        M.apply(self.backup)
        process = self.proc_entry(self.fixture_pid, 0, [], comm='dracut', state='Z')
        (process / 'cmdline').write_bytes(b'')
        M.rollback(self.backup)
        self.assertEqual(self.snapshot(), original)

    def test_live_build_with_empty_arguments_still_blocks_recovery(self):
        M.apply(self.backup)
        before = self.snapshot()
        for state in ('R', 'S', 'D'):
            with self.subTest(state=state):
                process = self.proc_entry(self.fixture_pid, 0, [], comm='dracut', state=state)
                (process / 'cmdline').write_bytes(b'')
                with self.assertRaisesRegex(M.core.IntegrationError, 'active'):
                    M.rollback(self.backup)
                self.assertEqual(self.snapshot(), before)

    def test_trial_installer_profiles_upgrade_and_rollback_exactly(self):
        for profile in ('original-v56', 'reviewed-public'):
            with self.subTest(profile=profile):
                self.install_fixture(profile)
                for path in M.core.targets():
                    path.unlink()
                M.core.install()
                before = self.snapshot()
                self.assertEqual(M.core.component_state(), 'installed-trial')
                self.assertEqual(M.check()['state'], 'upgrade-available')
                backup = M.BACKUP_ROOT / profile
                M.apply(backup)
                self.assertEqual(M.check()['state'], 'current')
                M.rollback(backup)
                self.assertEqual(before, self.snapshot())
                self.assertEqual(M.core.component_state(), 'installed-trial')

    def test_mixed_nine_file_profiles_refused_before_backup(self):
        for profile, fixed in [('original-v56', True), ('reviewed-public', True), ('reviewed-r6-hardened', False)]:
            with self.subTest(profile=profile):
                self.install_fixture(profile)
                if fixed:
                    p, b = next(iter(M.core.targets().items()))
                    p.write_bytes(b)  # A partial old/new exitrd inventory is unknown.
                before = self.snapshot()
                with self.assertRaises(M.core.IntegrationError):
                    M.apply(self.backup)
                self.assertEqual(before, self.snapshot())
                self.assertFalse(self.backup.exists())

    def assert_extra_component_entry_refused(self, action):
        for profile in ('reviewed-public', 'reviewed-r6', 'reviewed-r6-hardened'):
            self.install_fixture(profile)
            exitrd = {'reviewed-public': self.old_exitrd, 'reviewed-r6': self.previous_exitrd,
                      'reviewed-r6-hardened': M.core.targets()}[profile]
            for path, data in exitrd.items():
                path.write_bytes(data)
            for directory in (M.core.LIB, M.core.MOD):
                with self.subTest(action=action, profile=profile, directory=directory):
                    extra = directory / '.owner-kept-file'
                    extra.write_bytes(b'preserve this unrelated component directory entry\n')
                    retained = (extra.stat().st_ino, extra.read_bytes())
                    before = {p: (p.stat().st_ino, value) for p, value in self.snapshot().items()}
                    try:
                        with self.assertRaisesRegex(M.core.IntegrationError, 'Unexpected files in directory'):
                            if action == 'check':
                                M.check()
                            else:
                                M.apply(self.backup)
                        self.assertEqual(before, {p: (p.stat().st_ino, value) for p, value in self.snapshot().items()})
                        self.assertEqual((extra.stat().st_ino, extra.read_bytes()), retained)
                        self.assertFalse(M.BACKUP_ROOT.exists())
                        if action == 'check':
                            self.assertFalse(any(path.exists() for path in M.core.LOCK_PATHS))
                    finally:
                        extra.unlink()

    def test_check_refuses_extra_entries_in_old_and_current_component_directories(self):
        self.assert_extra_component_entry_refused('check')

    def test_apply_refuses_extra_entries_before_backup_or_source_writes(self):
        self.assert_extra_component_entry_refused('apply')

    def test_rollback_restores_named_sources_and_preserves_unrelated_component_entries(self):
        before = self.snapshot()
        M.apply(self.backup)
        extras = {}
        for directory in (M.core.LIB, M.core.MOD):
            path = directory / '.owner-kept-file'
            path.write_bytes(b'preserve during recovery\n')
            extras[path] = (path.stat().st_ino, path.read_bytes())
        M.rollback(self.backup)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual({p: (p.stat().st_ino, p.read_bytes()) for p in extras}, extras)
        self.assertEqual(M.load_backup(self.backup)['state'], 'rolled-back')

    def assert_concurrent_extra_prevents_apply_success(self, directory):
        before = self.snapshot()
        extra = directory / '.concurrent-owner-file'
        final_cli = M.desired(UUIDS)[M.gate_paths()[0]]
        real_replace, real_record = M.replace_file, M.write_record
        retained = None
        states = []
        def add_after_final_source(path, data, mode, **kwargs):
            nonlocal retained
            result = real_replace(path, data, mode, **kwargs)
            if path == M.gate_paths()[0] and data == final_cli:
                extra.write_bytes(b'preserve this concurrent privileged writer entry\n')
                retained = (extra.stat().st_ino, extra.read_bytes())
            return result
        def record(path, value):
            states.append(value['state'])
            return real_record(path, value)
        with mock.patch.object(M, 'replace_file', side_effect=add_after_final_source), \
                mock.patch.object(M, 'write_record', side_effect=record), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            with self.assertRaisesRegex(M.core.IntegrationError, 'Unexpected files in directory'):
                M.apply(self.backup)
        self.assertIsNotNone(retained)
        self.assertNotIn('CODE_UPDATE_VERIFIED', output.getvalue())
        self.assertNotIn('applied', states)
        self.assertEqual(M.load_backup(self.backup)['state'], 'rolled-back')
        self.assertEqual(self.snapshot(), before)
        self.assertEqual((extra.stat().st_ino, extra.read_bytes()), retained)
        M.rollback(self.backup)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual((extra.stat().st_ino, extra.read_bytes()), retained)

    def test_apply_final_inventory_rejects_concurrent_extra_library_entry(self):
        self.assert_concurrent_extra_prevents_apply_success(M.core.LIB)

    def test_apply_final_inventory_rejects_concurrent_extra_module_entry(self):
        self.assert_concurrent_extra_prevents_apply_success(M.core.MOD)

    def test_mixed_nine_file_backup_refused_before_restore(self):
        M.apply(self.backup)
        manifest = self.backup / 'manifest.json'
        record = json.loads(manifest.read_bytes())
        p, b = next(iter(M.core.targets().items()))
        record['files'][str(p)]['old'] = base64.b64encode(b).decode()
        manifest.write_text(json.dumps(record))
        before = self.snapshot()
        with self.assertRaises(M.core.IntegrationError):
            M.rollback(self.backup)
        self.assertEqual(before, self.snapshot())

    def test_gates_cli_first_and_publishes_cli_last_without_duplicate_writes(self):
        expected_gates = (self.ds['datashur-maint'], self.ds['module-setup.sh'], M.core.MOD / 'module-setup.sh')
        real = M.replace_file
        events = []
        def trace(path, data, mode, **kwargs):
            if path in self.snapshot():
                events.append((path, data))
            return real(path, data, mode, **kwargs)
        with mock.patch.object(M, 'replace_file', side_effect=trace):
            M.apply(self.backup)
            self.assertEqual(events[:3], [(p, M.GATE) for p in expected_gates])
            self.assertEqual([p for p, _ in events[-3:]], [expected_gates[1], expected_gates[2], expected_gates[0]])
            self.assertEqual(len(events), 12)
            events.clear()
            M.rollback(self.backup)
            self.assertEqual(events[:3], [(p, M.GATE) for p in expected_gates])
            self.assertEqual([p for p, _ in events[-3:]], [expected_gates[1], expected_gates[2], expected_gates[0]])
            self.assertEqual(len(events), 12)

    def test_old_cli_started_before_last_gate_prevents_dependency_writes(self):
        real = M.replace_file
        before = self.snapshot()
        entrant = None
        def launch(path, data, mode, **kwargs):
            nonlocal entrant
            result = real(path, data, mode, **kwargs)
            if path == M.core.MOD / 'module-setup.sh' and data == M.GATE and entrant is None:
                entrant = self.proc_entry(self.fixture_pid, 0, [b'bash', b'/usr/local/sbin/datashur-maint', b'candidate'], comm='bash')
            return result
        with mock.patch.object(M, 'replace_file', side_effect=launch):
            with self.assertRaises(M.core.IntegrationError):
                M.apply(self.backup)
        for p, value in before.items():
            if p not in M.gate_paths():
                self.assertEqual((p.read_bytes(), stat.S_IMODE(p.stat().st_mode)), value)
        for p in entrant.iterdir():
            p.unlink()
        entrant.rmdir()
        M.rollback(self.backup)
        self.assertEqual(before, self.snapshot())

    def test_terminal_rollback_retry_is_read_only_and_exact(self):
        M.apply(self.backup)
        M.rollback(self.backup)
        inodes = {p: p.stat().st_ino for p in self.snapshot()}
        manifest = self.backup / 'manifest.json'
        journal_inode = manifest.stat().st_ino
        M.rollback(self.backup)
        self.assertEqual(inodes, {p: p.stat().st_ino for p in self.snapshot()})
        self.assertEqual(journal_inode, manifest.stat().st_ino)
        self.ds['common.sh'].write_bytes(b'later owner change')
        before = self.snapshot()
        with self.assertRaises(M.core.IntegrationError):
            M.rollback(self.backup)
        self.assertEqual(before, self.snapshot())

    def interrupted_terminal_rollback(self):
        M.apply(self.backup)
        real_sync = M.core.fsync_publication
        def interrupt_after_terminal_rename(path, staging):
            if path == self.backup / 'manifest.json':
                if json.loads(path.read_bytes())['state'] == 'rolled-back':
                    raise KeyboardInterrupt
            return real_sync(path, staging)
        with mock.patch.object(M.core, 'fsync_publication', side_effect=interrupt_after_terminal_rename):
            with self.assertRaises(KeyboardInterrupt):
                M.rollback(self.backup)
        self.assertEqual(json.loads((self.backup / 'manifest.json').read_bytes())['state'], 'rolled-back')

    def test_terminal_rollback_retry_syncs_record_before_reporting_success(self):
        self.interrupted_terminal_rollback()
        events = []
        real_sync, real_print = M.core.fsync_dir, print
        def sync(directory):
            real_sync(directory)
            events.append(('sync', directory))
        def report(*args, **kwargs):
            if args and str(args[0]).startswith('CODE_ALREADY_ROLLED_BACK'):
                events.append(('reported', self.backup))
            return real_print(*args, **kwargs)
        with mock.patch.object(M.core, 'fsync_dir', side_effect=sync), \
                mock.patch('builtins.print', side_effect=report):
            M.rollback(self.backup)
        self.assertIn(('sync', self.backup), events)
        self.assertLess(events.index(('sync', self.backup)), events.index(('reported', self.backup)))

    def test_apply_syncs_terminal_record_before_excluding_it(self):
        self.interrupted_terminal_rollback()
        second = M.BACKUP_ROOT / 'after-terminal-rollback'
        synced = set()
        real_sync, real_record = M.core.fsync_dir, M.write_record
        def sync(directory):
            real_sync(directory)
            synced.add(directory)
        def record(path, data):
            if path == second:
                self.assertIn(self.backup, synced,
                              'old terminal record must be durable before starting another migration')
            return real_record(path, data)
        with mock.patch.object(M.core, 'fsync_dir', side_effect=sync), \
                mock.patch.object(M, 'write_record', side_effect=record):
            M.apply(second)
        self.assertEqual(json.loads((second / 'manifest.json').read_bytes())['state'], 'applied')

    def test_check_does_not_sync_terminal_records(self):
        self.interrupted_terminal_rollback()
        with mock.patch.object(M.core, 'fsync_dir', side_effect=AssertionError('check must remain read-only')):
            self.assertEqual(M.check()['state'], 'upgrade-available')

    def test_retry_after_backup_root_creation_syncs_parent_before_record(self):
        real_mkdir = Path.mkdir
        def interrupt_after_mkdir(path, *args, **kwargs):
            result = real_mkdir(path, *args, **kwargs)
            if path == M.BACKUP_ROOT:
                raise KeyboardInterrupt
            return result
        with mock.patch.object(Path, 'mkdir', interrupt_after_mkdir):
            with self.assertRaises(KeyboardInterrupt):
                M.apply(self.backup)
        self.assertTrue(M.BACKUP_ROOT.is_dir())
        self.assertFalse(self.backup.exists())
        synced = set()
        real_sync, real_record = M.core.fsync_dir, M.write_record
        def sync(directory):
            real_sync(directory)
            synced.add(directory)
        def record(path, data):
            self.assertIn(M.BACKUP_ROOT.parent, synced,
                          'backup root directory entry must be durable before publishing a backup')
            return real_record(path, data)
        with mock.patch.object(M.core, 'fsync_dir', side_effect=sync), \
                mock.patch.object(M, 'write_record', side_effect=record):
            M.apply(self.backup)
        self.assertEqual(json.loads((self.backup / 'manifest.json').read_bytes())['state'], 'applied')

    def historical_r6_backup(self):
        before = self.snapshot()
        previous = {**self.versions['reviewed-r6'], **self.previous_exitrd}
        record = {'schema': 1, 'state': 'applied', 'root_uuid': UUIDS['DS_ROOT_UUID'], 'auto': False,
                  'files': {str(p): {'old': base64.b64encode(data).decode(), 'mode': mode,
                                    'new_sha256': digest(previous[p])}
                            for p, (data, mode) in before.items()}}
        M.BACKUP_ROOT.mkdir(mode=0o700)
        self.backup.mkdir(mode=0o700)
        M.write_record(self.backup, record)
        for path, data in previous.items():
            M.replace_file(path, data, before[path][1])
        return before

    def test_historical_r6_backup_allows_hardened_upgrade_and_ordered_rollback_chain(self):
        original = self.historical_r6_backup()
        previous = self.snapshot()
        historical_manifest = (self.backup / 'manifest.json').read_bytes()
        with mock.patch.object(M.core, 'fsync_dir', side_effect=AssertionError('check must remain read-only')):
            result = M.check()
        self.assertEqual((result['profile'], result['exitrd'], result['state']),
                         ('reviewed-r6', 'previous-r6', 'upgrade-available'))
        newer = M.BACKUP_ROOT / 'hardened-update'
        synced = set()
        real_sync, real_record = M.core.fsync_dir, M.write_record
        def sync(directory):
            real_sync(directory)
            synced.add(directory)
        def record(path, data):
            if path == newer:
                self.assertIn(self.backup, synced,
                              'historical applied record must be durable before it is excluded')
            return real_record(path, data)
        with mock.patch.object(M.core, 'fsync_dir', side_effect=sync), \
                mock.patch.object(M, 'write_record', side_effect=record):
            M.apply(newer)
        self.assertEqual(M.check()['profile'], 'reviewed-r6-hardened')
        self.assertEqual(M.check()['state'], 'current')
        self.assertEqual((self.backup / 'manifest.json').read_bytes(), historical_manifest)
        with self.assertRaisesRegex(M.core.IntegrationError, 'Another migration record'):
            M.rollback(self.backup)
        M.rollback(newer)
        self.assertEqual(self.snapshot(), previous)
        M.rollback(self.backup)
        self.assertEqual(self.snapshot(), original)

    def test_published_r36_upgrade_preserves_its_backup_and_rolls_back_in_order(self):
        published = {**self.exitrd, 'candidate-verify.py': '# published R36 verifier\n'}
        self.assert_published_migration('published-r36', published, 'R36_EXITRD_HASHES')

    def test_f8_update_preserves_installed_files_and_prior_backup_on_ordered_rollback(self):
        published = {**self.exitrd, 'payload-builder.py': '# previous builder\n'}
        self.assert_published_migration('published-f8f745e', published, 'F8_EXITRD_HASHES')

    def test_builder_only_upgrade_preserves_earlier_backup_and_ordered_rollback(self):
        original = self.snapshot()
        prior = {**self.exitrd, 'payload-builder.py': '# previous builder\n'}
        with mock.patch.object(M.core, 'FILES', prior):
            M.apply(self.backup)
        installed = self.snapshot()
        manifest = self.backup / 'manifest.json'
        saved = manifest.read_bytes()
        newer = M.BACKUP_ROOT / 'builder-update'
        hashes = {name: digest(source.encode()) for name, source in prior.items()}
        with mock.patch.object(M, 'F8_EXITRD_HASHES', hashes):
            self.assertEqual(M.check()['state'], 'upgrade-available')
            M.apply(newer)
            self.assertEqual(M.check()['state'], 'current')
            self.assertEqual({p for p, v in self.snapshot().items() if v != installed[p]},
                             {M.core.LIB / 'payload-builder.py'})
            self.assertEqual(manifest.read_bytes(), saved)
            with self.assertRaisesRegex(M.core.IntegrationError, 'Another migration record'):
                M.rollback(self.backup)
            M.rollback(newer)
            self.assertEqual(self.snapshot(), installed)
            M.rollback(self.backup)
            self.assertEqual(self.snapshot(), original)

    def test_prior_builder_journal_rejects_newer_original_and_blocks_pending_update(self):
        prior = {**self.exitrd, 'payload-builder.py': '# previous builder\n'}
        with mock.patch.object(M.core, 'FILES', prior):
            M.apply(self.backup)
        installed = self.snapshot()
        hashes = {name: digest(source.encode()) for name, source in prior.items()}
        with mock.patch.object(M, 'F8_EXITRD_HASHES', hashes):
            record = M.load_backup(self.backup)
            record['state'] = 'applying'
            M.write_record(self.backup, record)
            with self.assertRaisesRegex(M.core.IntegrationError, 'Interrupted migration'):
                M.apply(M.BACKUP_ROOT / 'blocked')
            for p, data in M.core.targets().items():
                record['files'][str(p)]['old'] = base64.b64encode(data).decode()
            M.write_record(self.backup, record)
            with self.assertRaisesRegex(M.core.IntegrationError, 'unsupported original inventory'):
                M.rollback(self.backup)
            self.assertEqual(self.snapshot(), installed)

    def test_f8_journal_rejects_mixed_targets_and_a_future_original(self):
        before = self.snapshot()
        M.apply(self.backup)
        record = json.loads((self.backup / 'manifest.json').read_bytes())
        current = self.snapshot()
        historical = self.versions['published-f8f745e']
        cli, module = self.ds['datashur-maint'], self.ds['module-setup.sh']
        record['files'][str(cli)]['new_sha256'] = digest(historical[cli])
        hashes = {p.name: digest(b) for p, b in M.core.targets().items()}
        hashes['payload-builder.py'] = digest(b'# previous builder\n')
        record['files'][str(M.core.LIB / 'payload-builder.py')]['new_sha256'] = hashes['payload-builder.py']
        with mock.patch.object(M, 'F8_EXITRD_HASHES', hashes):
            M.write_record(self.backup, record)
            with self.assertRaisesRegex(M.core.IntegrationError, 'complete current or historical'):
                M.rollback(self.backup)
            record['files'][str(module)]['new_sha256'] = digest(historical[module])
            M.write_record(self.backup, record)
            M.load_backup(self.backup)
            for p, (data, _) in current.items():
                record['files'][str(p)]['old'] = base64.b64encode(data).decode()
            M.write_record(self.backup, record)
            with self.assertRaisesRegex(M.core.IntegrationError, 'unsupported original inventory'):
                M.rollback(self.backup)
        self.assertNotEqual(before, current)
        self.assertEqual(self.snapshot(), current)

    def assert_published_migration(self, profile, published, hash_table):
        original = self.snapshot()
        hashes = {name: digest(source.encode()) for name, source in published.items()}
        old_sources = M.DATASHUR_FILES | {n: self.versions[profile][self.ds[n]].decode()
                                          for n in ('datashur-maint', 'module-setup.sh')}
        old_profiles = [dict(p, name='reviewed-r6-hardened') if p['name'] == profile else p
                        for p in M.core.BASELINE_PROFILES if p['name'] != 'reviewed-r6-hardened']
        with mock.patch.object(M.core, 'FILES', published), \
                mock.patch.object(M, 'DATASHUR_FILES', old_sources), \
                mock.patch.object(M.core, 'BASELINE_PROFILES', old_profiles):
            M.apply(self.backup)
        installed = self.snapshot()
        receipt = (self.backup / 'manifest.json').read_bytes()
        newer = M.BACKUP_ROOT / 'verifier-update'
        with mock.patch.object(M, hash_table, hashes, create=True):
            self.assertEqual(M.check()['profile'], profile)
            self.assertEqual(M.check()['state'], 'upgrade-available')
            M.apply(newer)
            self.assertEqual(M.check()['state'], 'current')
            self.assertEqual((self.backup / 'manifest.json').read_bytes(), receipt)
            if profile == 'published-f8f745e':
                self.assertEqual({p for p, value in self.snapshot().items() if value != installed[p]},
                                 {self.ds['datashur-maint'], self.ds['module-setup.sh'],
                                  M.core.LIB / 'payload-builder.py'})
            with self.assertRaisesRegex(M.core.IntegrationError, 'Another migration record'):
                M.rollback(self.backup)
            M.rollback(newer)
            self.assertEqual(self.snapshot(), installed)
            M.rollback(self.backup)
            self.assertEqual(self.snapshot(), original)

    def test_historical_r6_pending_record_is_not_excluded(self):
        original = self.historical_r6_backup()
        record = json.loads((self.backup / 'manifest.json').read_bytes())
        record['state'] = 'applying'
        M.write_record(self.backup, record)
        before = self.snapshot()
        with self.assertRaisesRegex(M.core.IntegrationError, 'Interrupted migration'):
            M.apply(M.BACKUP_ROOT / 'blocked-hardened-update')
        self.assertEqual(self.snapshot(), before)
        M.rollback(self.backup)
        self.assertEqual(self.snapshot(), original)

    def test_historical_r6_backup_rejects_mixed_target_hash_bundles(self):
        self.historical_r6_backup()
        record = json.loads((self.backup / 'manifest.json').read_bytes())
        path = M.core.LIB / 'candidate-verify.py'
        record['files'][str(path)]['new_sha256'] = digest(M.core.targets()[path])
        M.write_record(self.backup, record)
        before = self.snapshot()
        with self.assertRaises(M.core.IntegrationError):
            M.rollback(self.backup)
        self.assertEqual(self.snapshot(), before)

    def test_historical_r6_backup_rejects_impossible_hardened_original_inventory(self):
        self.historical_r6_backup()
        record = json.loads((self.backup / 'manifest.json').read_bytes())
        for path, data in M.desired(UUIDS).items():
            record['files'][str(path)]['old'] = base64.b64encode(data).decode()
        M.write_record(self.backup, record)
        before = self.snapshot()
        with self.assertRaises(M.core.IntegrationError):
            M.rollback(self.backup)
        self.assertEqual(self.snapshot(), before)

    def test_stale_rollback_a_cannot_undo_applied_or_pending_b(self):
        M.apply(self.backup)
        M.rollback(self.backup)
        second = M.BACKUP_ROOT / 'second'
        M.apply(second)
        for state in ('applied', 'applying'):
            with self.subTest(state=state):
                manifest = second / 'manifest.json'
                record = json.loads(manifest.read_bytes())
                record['state'] = state
                manifest.write_text(json.dumps(record))
                before = self.snapshot()
                with self.assertRaises(M.core.IntegrationError):
                    M.rollback(self.backup)
                self.assertEqual(before, self.snapshot())
                self.assertEqual(json.loads(manifest.read_bytes())['state'], state)
        M.rollback(second)

    def test_check_and_apply_identify_active_journal_after_manual_restore(self):
        M.apply(self.backup)
        self.install_fixture('original-v56')
        before = self.snapshot()
        second = M.BACKUP_ROOT / 'second'
        journal = self.backup / 'manifest.json'
        manifest = journal.read_bytes()
        for action in (M.check, lambda: M.apply(second)):
            with self.assertRaises(M.core.IntegrationError) as raised:
                action()
            self.assertIn(str(self.backup), str(raised.exception))
            self.assertEqual(journal.read_bytes(), manifest)
        self.assertFalse(second.exists())
        self.assertEqual(before, self.snapshot())
        M.rollback(self.backup)
        self.assertEqual(M.check()['state'], 'upgrade-available')

    def test_other_pending_transaction_blocks_selected_active_rollback(self):
        M.apply(self.backup)
        second = M.BACKUP_ROOT / 'second'
        second.mkdir(mode=0o700)
        record = json.loads((self.backup / 'manifest.json').read_bytes())
        record['state'] = 'prepared'
        (second / 'manifest.json').write_text(json.dumps(record))
        (second / 'manifest.json').chmod(0o600)
        before = self.snapshot()
        with self.assertRaises(M.core.IntegrationError):
            M.rollback(self.backup)
        self.assertEqual(before, self.snapshot())

    def instantiate(self, source):
        for name, value in UUIDS.items():
            source = source.replace('<' + name + '>', value)
        return source.encode()

    def query(self, argv, **kwargs):
        if argv[0] == 'findmnt':
            return UUIDS['DS_ROOT_UUID']
        if argv[0] == 'rpm':
            return '\n'.join(sorted(M.core.PACKAGES))
        raise AssertionError('Unexpected external command: ' + repr(argv))

    def read_inert(self, path, limit=2*1024*1024):
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o022:
            raise M.core.IntegrationError('Unsafe inert file')
        data = path.read_bytes()
        if len(data) > limit:
            raise M.core.IntegrationError('Oversized inert file')
        return data

    def private_inert(self, path, directory=False):
        info = path.lstat()
        if (not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
                or info.st_mode & 0o077):
            raise M.core.IntegrationError('Inert backup is not private')

    def install_fixture(self, profile):
        for p, b in {**self.versions[profile], **self.old_exitrd}.items():
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(b)
            p.chmod(0o750 if p.name == 'datashur-maint' else 0o640)
        M.core.RAM.mkdir(exist_ok=True)

    def snapshot(self):
        return {p: (p.read_bytes(), stat.S_IMODE(p.stat().st_mode))
                for p in (*self.ds.values(), *M.core.targets())}

    def assert_host_check_edit_stops_before_backup(self, path, edited):
        before = self.snapshot()
        original, mode = before[path]
        def edit_during_rpm(argv, **kwargs):
            if argv[0] == 'rpm':
                path.write_bytes(edited)
            return self.query(argv, **kwargs)
        with mock.patch.object(M.core, 'query', side_effect=edit_during_rpm):
            with self.assertRaises(M.core.IntegrationError):
                M.apply(self.backup)
        self.assertEqual(self.snapshot(), {**before, path: (edited, mode)})
        self.assertFalse(M.BACKUP_ROOT.exists())
        path.write_bytes(original)
        self.assertEqual(M.check()['state'], 'upgrade-available')
        M.apply(self.backup)
        M.rollback(self.backup)
        self.assertEqual(self.snapshot(), before)

    def test_cli_edit_during_rpm_leaves_no_invalid_journal(self):
        path = self.ds['datashur-maint']
        self.assert_host_check_edit_stops_before_backup(path, path.read_bytes() + b'# owner edit\n')

    def test_boot_uuid_edit_during_rpm_preserved_before_backup(self):
        common = self.ds['common.sh']
        edited = common.read_bytes().replace(UUIDS['DS_BOOT_UUID'].encode(), b'abcdef12-0000-0000-0000-000000000001')
        self.assert_host_check_edit_stops_before_backup(common, edited)

    def test_root_uuid_edit_during_rpm_preserved_before_backup(self):
        common = self.ds['common.sh']
        edited = common.read_bytes().replace(UUIDS['DS_ROOT_UUID'].encode(), b'abcdef12-0000-0000-0000-000000000002')
        self.assert_host_check_edit_stops_before_backup(common, edited)

    def test_apply_preserves_root_uuid_edit_during_final_rpm_query(self):
        path = self.ds['common.sh']
        before = self.snapshot()
        installed = self.versions['reviewed-r6-hardened'][path]
        edited = installed.replace(UUIDS['DS_ROOT_UUID'].encode(), b'abcdef12-0000-0000-0000-000000000003')
        def change_during_final_query(argv, **kwargs):
            result = self.query(argv, **kwargs)
            if argv[0] == 'rpm' and path.read_bytes() == installed:
                path.write_bytes(edited)
            return result
        with mock.patch.object(M.core, 'query', side_effect=change_during_final_query), \
                contextlib.redirect_stdout(io.StringIO()) as output, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(M.core.IntegrationError):
                M.apply(self.backup)
        self.assertEqual(path.read_bytes(), edited)
        self.assertNotIn('CODE_UPDATE_VERIFIED', output.getvalue())
        self.assertEqual(M.load_backup(self.backup)['state'], 'applying')
        path.write_bytes(installed)
        M.rollback(self.backup)
        self.assertEqual(self.snapshot(), before)

    def test_check_compares_root_to_captured_uuid_when_live_common_changes_back(self):
        common = self.ds['common.sh']
        correct = common.read_bytes()
        wrong = correct.replace(UUIDS['DS_ROOT_UUID'].encode(), b'abcdef12-0000-0000-0000-000000000002')
        common.write_bytes(wrong)
        captured = False
        def capture(path, **kwargs):
            nonlocal captured
            data = self.read_inert(path, **kwargs)
            if path == common and not captured:
                captured = True
                common.write_bytes(correct)
            return data
        with mock.patch.object(M.core, 'trusted_bytes', side_effect=capture):
            with self.assertRaisesRegex(M.core.IntegrationError, 'root filesystem'):
                M.check()
        self.assertTrue(captured)
        self.assertEqual(common.read_bytes(), correct)
        self.assertFalse(M.BACKUP_ROOT.exists())

    def test_old_and_public_upgrade_preserving_uuid_modes_and_auto(self):
        for profile in ('original-v56', 'reviewed-public'):
            with self.subTest(profile=profile):
                self.install_fixture(profile)
                M.core.AUTO.write_bytes(M.core.AUTO_CONFIG)
                M.core.AUTO.chmod(0o644)
                before = self.snapshot()
                backup = M.BACKUP_ROOT / profile
                M.apply(backup)
                for p, b in self.versions['reviewed-r6-hardened'].items():
                    self.assertEqual(p.read_bytes(), b)
                for p in M.core.targets():
                    self.assertEqual(p.read_text(), '# fixed inert ' + p.name + '\n')
                self.assertEqual(M.core.AUTO.read_bytes(), M.core.AUTO_CONFIG)
                self.assertEqual({p: v[1] for p,v in before.items()}, {p:v[1] for p,v in self.snapshot().items()})
                self.assertEqual(M.check()['state'], 'current')
                M.rollback(backup)
                self.assertEqual(before, self.snapshot())

    def test_check_is_read_only(self):
        before = {p: (p.stat().st_ino, p.read_bytes()) for p in self.snapshot()}
        self.assertEqual(M.check()['state'], 'upgrade-available')
        self.assertFalse(M.BACKUP_ROOT.exists())
        self.assertFalse(any(p.exists() for p in M.core.LOCK_PATHS))
        self.assertEqual(before, {p: (p.stat().st_ino, p.read_bytes()) for p in self.snapshot()})

    def test_enabled_selinux_is_still_refused_before_backup(self):
        original_exists = Path.exists
        def exists(path):
            return True if str(path) == '/sys/fs/selinux/enforce' else original_exists(path)
        before = self.snapshot()
        with mock.patch.object(Path, 'exists', exists), self.assertRaisesRegex(M.core.IntegrationError, 'SELinux'):
            M.apply(self.backup)
        self.assertEqual(before, self.snapshot())
        self.assertFalse(self.backup.exists())

    def test_unknown_or_mixed_files_refused_without_backup_or_changes(self):
        self.ds['datashur-maint'].write_bytes(b'unknown source')
        before = self.snapshot()
        with self.assertRaises(M.core.IntegrationError):
            M.apply(self.backup)
        self.assertEqual(before, self.snapshot())
        self.assertFalse(self.backup.exists())

    def test_unknown_auto_configuration_refused(self):
        M.core.AUTO.write_bytes(b'foreign config')
        before = self.snapshot()
        with self.assertRaises(M.core.IntegrationError):
            M.apply(self.backup)
        self.assertEqual(before, self.snapshot())
        self.assertFalse(self.backup.exists())

    def test_current_apply_is_noop(self):
        M.apply(self.backup)
        before = {p: p.stat().st_ino for p in self.snapshot()}
        M.apply(M.BACKUP_ROOT / 'unnecessary')
        self.assertFalse((M.BACKUP_ROOT / 'unnecessary').exists())
        self.assertEqual(before, {p: p.stat().st_ino for p in self.snapshot()})

    def test_public_and_stale_lock_refused_before_apply_or_rollback_changes(self):
        lock = M.core.LOCK_PATHS[0]
        lock.touch(mode=0o600)
        inode = lock.stat().st_ino
        for operation in (M.apply, M.rollback):
            with self.subTest(operation=operation.__name__):
                before = self.snapshot()
                lock.chmod(0o644)
                with lock.open('rb'):
                    with self.assertRaisesRegex(M.core.IntegrationError, 'reboot'):
                        operation(self.backup)
                    self.assertEqual(stat.S_IMODE(lock.stat().st_mode), 0o644)
                    lock.chmod(0o600)
                    with self.assertRaisesRegex(M.core.IntegrationError, 'private maintenance lock'):
                        operation(self.backup)
                self.assertEqual(before, self.snapshot())
                operation(self.backup)
                self.assertEqual(lock.stat().st_ino, inode)

    def test_apply_reports_both_errors_and_keeps_a_usable_recovery_command(self):
        original = self.snapshot()
        real_replace = M.replace_file
        failing_path = self.ds['common.sh']
        def inject_errors(path, data, mode, **kwargs):
            if path == failing_path:
                raise OSError('inert migration write failed')
            if path == M.gate_paths()[0] and data == original[path][0]:
                raise OSError('inert rollback write failed')
            return real_replace(path, data, mode, **kwargs)

        with mock.patch.object(M, 'replace_file', side_effect=inject_errors), \
                mock.patch.object(M.sys, 'argv', [M.__file__, 'apply']), \
                mock.patch.object(M.resource, 'setrlimit'), mock.patch.object(M.signal, 'signal'), \
                mock.patch.object(M.os, 'umask'), contextlib.redirect_stderr(io.StringIO()) as errors, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(M.main(), 1)
        self.assertIn('Migration failed: inert migration write failed', errors.getvalue())
        self.assertIn('Automatic rollback failed', errors.getvalue())
        self.assertIn('inert rollback write failed', errors.getvalue())
        recovery = next(s for s in output.getvalue().splitlines() if s.startswith('RECOVERY: '))
        backup = Path(shlex.split(recovery.removeprefix('RECOVERY: '))[-1])
        self.assertEqual(M.load_backup(backup)['state'], 'rolling-back')
        M.rollback(backup)
        self.assertEqual(self.snapshot(), original)

    def test_partial_failure_automatically_restores_all_bytes_and_modes(self):
        before = self.snapshot()
        real = M.replace_file
        calls = 0
        def fail_once(path, data, mode, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 8:
                raise OSError('inert disk failure')
            return real(path, data, mode, **kwargs)
        with mock.patch.object(M, 'replace_file', side_effect=fail_once):
            with self.assertRaises(OSError):
                M.apply(self.backup)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(json.loads((self.backup / 'manifest.json').read_bytes())['state'], 'rolled-back')

    def assert_owner_publication_survives_apply_failure(self, *, exchanged):
        before = self.snapshot()
        target = self.ds['common.sh']
        replacement = self.root / 'owner-publication'
        replacement.write_bytes(M.desired(UUIDS)[target])
        replacement.chmod(before[target][1])
        owner_inode = replacement.stat().st_ino
        real_exchange = M.core.rename_atomic

        def fail_publication(staged, destination, flags):
            if destination == target and replacement.exists():
                if exchanged:
                    real_exchange(staged, destination, flags)
                replacement.replace(target)
                raise OSError('inert publication failure')
            return real_exchange(staged, destination, flags)

        with mock.patch.object(M.core, 'rename_atomic', side_effect=fail_publication):
            with self.assertRaises((OSError, M.core.IntegrationError)):
                M.apply(self.backup)
        self.assertEqual((target.stat().st_ino, target.read_bytes()), (owner_inode, M.desired(UUIDS)[target]))
        self.assertEqual(M.load_backup(self.backup)['state'], 'applying')
        self.assertTrue(all(gate.read_bytes() == M.GATE for gate in M.gate_paths()))
        target.replace(replacement)
        target.write_bytes(before[target][0])
        target.chmod(before[target][1])
        M.rollback(self.backup)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(replacement.stat().st_ino, owner_inode)

    def test_auto_rollback_refuses_owner_publication_before_exchange(self):
        self.assert_owner_publication_survives_apply_failure(exchanged=False)

    def test_auto_rollback_refuses_owner_replacement_after_exchange(self):
        self.assert_owner_publication_survives_apply_failure(exchanged=True)

    def test_auto_rollback_preserves_unvisited_target_after_other_dependency_fails(self):
        target = M.core.LIB / 'payload-builder.py'
        old = self.snapshot()
        new = M.desired(UUIDS)[target]
        inode = target.stat().st_ino
        real = M.replace_file

        def fail_other(path, data, mode, **kwargs):
            if path == self.ds['common.sh']:
                target.write_bytes(new)
                raise OSError('another dependency could not be staged')
            return real(path, data, mode, **kwargs)

        with mock.patch.object(M, 'replace_file', side_effect=fail_other):
            with self.assertRaises((OSError, M.core.IntegrationError)):
                M.apply(self.backup)
        self.assertEqual((target.stat().st_ino, target.read_bytes()), (inode, new))
        self.assertEqual(M.load_backup(self.backup)['state'], 'applying')
        self.assertTrue(all(gate.read_bytes() == M.GATE for gate in M.gate_paths()))
        target.write_bytes(old[target][0])
        M.rollback(self.backup)
        self.assertEqual(self.snapshot(), old)

    def test_auto_rollback_keeps_gates_closed_on_unvisited_dependency_change_during_recovery(self):
        target = M.core.LIB / 'payload-builder.py'
        old = self.snapshot()
        new = M.desired(UUIDS)[target]
        replace, write_record = M.replace_file, M.write_record

        def fail_update(path, data, mode, **kwargs):
            if path == self.ds['common.sh']:
                raise OSError('dependency staging failed')
            return replace(path, data, mode, **kwargs)

        def edit_after_preflight(backup, record):
            write_record(backup, record)
            if record['state'] == 'rolling-back':
                target.write_bytes(new)

        with mock.patch.object(M, 'replace_file', side_effect=fail_update), \
                mock.patch.object(M, 'write_record', side_effect=edit_after_preflight):
            with self.assertRaises(M.core.IntegrationError):
                M.apply(self.backup)
        self.assertEqual(target.read_bytes(), new)
        self.assertEqual(M.load_backup(self.backup)['state'], 'rolling-back')
        self.assertTrue(all(gate.read_bytes() == M.GATE for gate in M.gate_paths()))
        target.write_bytes(old[target][0])
        M.rollback(self.backup)
        self.assertEqual(self.snapshot(), old)

    def test_auto_rollback_keeps_identical_owner_inode_displaced_after_precheck(self):
        before = self.snapshot()
        target = self.ds['common.sh']
        data = M.desired(UUIDS)[target]
        other = self.root / 'saved-owner-copy'
        other.write_bytes(data)
        other.chmod(before[target][1])
        owner_inode = other.stat().st_ino
        exchange = M.core.rename_atomic

        def edit_during_rollback(staged, destination, flags):
            if destination == target and staged.read_bytes() == before[target][0]:
                other.replace(target)
            exchange(staged, destination, flags)

        with mock.patch.object(M.core, 'host_check', side_effect=OSError('late host check failed')), \
                mock.patch.object(M.core, 'rename_atomic', side_effect=edit_during_rollback):
            with self.assertRaises((OSError, M.core.IntegrationError)):
                M.apply(self.backup)
        slot = M.exchange_slot(target, self.backup)
        self.assertTrue(slot.exists(), 'the displaced owner file must survive automatic rollback')
        retained, = slot.iterdir()
        self.assertEqual((retained.stat().st_ino, retained.read_bytes()), (owner_inode, data))
        self.assertEqual(M.load_backup(self.backup)['state'], 'rolling-back')
        self.assertTrue(all(gate.read_bytes() == M.GATE for gate in M.gate_paths()))
        with self.assertRaisesRegex(M.core.IntegrationError, 'Conflicting file retained'):
            M.rollback(self.backup)
        retained.rename(other)
        M.rollback(self.backup)
        self.assertEqual(other.stat().st_ino, owner_inode)
        self.assertEqual(self.snapshot(), before)

    def test_auto_rollback_recovers_exchange_completed_before_error(self):
        before = self.snapshot()
        target = self.ds['common.sh']
        exchange = M.core.rename_atomic
        events = []

        def interrupt_after_exchange(staged, destination, flags):
            exchange(staged, destination, flags)
            if destination == target and not events:
                events.append(destination.read_bytes())
                raise KeyboardInterrupt

        with mock.patch.object(M.core, 'rename_atomic', side_effect=interrupt_after_exchange):
            with self.assertRaises(KeyboardInterrupt):
                M.apply(self.backup)
        self.assertEqual(events, [M.desired(UUIDS)[target]])
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(M.load_backup(self.backup)['state'], 'rolled-back')

    def test_auto_rollback_leaves_unpublished_gates_on_their_original_inodes(self):
        before = self.snapshot()
        gates = M.gate_paths()
        unchanged = {path: path.stat().st_ino for path in gates[1:]}
        real = M.replace_file

        def fail_second_gate(path, data, mode, **kwargs):
            if path == gates[1] and data == M.GATE:
                raise OSError('second gate could not be staged')
            return real(path, data, mode, **kwargs)

        with mock.patch.object(M, 'replace_file', side_effect=fail_second_gate):
            with self.assertRaisesRegex(OSError, 'second gate'):
                M.apply(self.backup)
        self.assertEqual(unchanged, {path: path.stat().st_ino for path in unchanged})
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(M.load_backup(self.backup)['state'], 'rolled-back')

    def test_killed_apply_leaves_gates_and_explicit_rollback_recovers(self):
        before = self.snapshot()
        real = M.replace_file
        calls = 0
        class PowerLoss(BaseException):
            pass
        def killed(path, data, mode, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 6:
                raise PowerLoss()
            return real(path, data, mode, **kwargs)
        with mock.patch.object(M, 'replace_file', side_effect=killed):
            with self.assertRaises(PowerLoss):
                M.apply(self.backup)
        with self.assertRaises(M.core.IntegrationError):
            M.check()
        for path in M.gate_paths():
            self.assertEqual(path.read_bytes(), M.GATE)
        M.rollback(self.backup)
        self.assertEqual(before, self.snapshot())

    def assert_sigkill_staging_recovery(self, directory, *, after=False):
        if __package__:
            from .fork_fixture import wait_for_crash
        else:
            from fork_fixture import wait_for_crash

        neighbor = self.root / '.v56-r6-owner-file'
        neighbor.write_bytes(b'Unrelated owner file: preserve this exact object.\n')
        unrelated = (neighbor.stat().st_ino, neighbor.read_bytes())
        before = self.snapshot()
        def interrupted_apply():
            exchange = M.core.rename_atomic
            def kill_at_exchange(source, destination, flags):
                if destination.parent == directory and flags == 2:
                    if after:
                        exchange(source, destination, flags)
                    os.kill(os.getpid(), signal.SIGKILL)
                return exchange(source, destination, flags)
            # The fixture's /proc contains the parent PID only. All
            # source writes, locks, fsyncs and the kill remain real.
            with mock.patch.object(M, 'processes_idle'), mock.patch.object(
                    M.core, 'rename_atomic', side_effect=kill_at_exchange):
                M.apply(self.backup)

        status = wait_for_crash(interrupted_apply, f'staging boundary: {directory}')
        self.assertTrue(os.WIFSIGNALED(status))
        self.assertEqual(os.WTERMSIG(status), signal.SIGKILL)
        M.rollback(self.backup)
        self.assertEqual(before, self.snapshot())
        retry = M.BACKUP_ROOT / 'retry'
        M.apply(retry)
        self.assertEqual(M.core.component_state(), 'installed-trial')
        for component_directory in (M.core.LIB, M.core.MOD):
            self.assertEqual(set(component_directory.iterdir()),
                             {p for p in M.core.targets() if p.parent == component_directory})
        self.assertEqual((neighbor.stat().st_ino, neighbor.read_bytes()), unrelated)
        M.rollback(retry)
        self.assertEqual(before, self.snapshot())

    @unittest.skipUnless(hasattr(os, 'fork'), 'Requires POSIX fork and SIGKILL')
    def test_sigkill_library_staging_preserves_inventory_and_unrelated_files(self):
        self.assert_sigkill_staging_recovery(M.core.LIB)

    @unittest.skipUnless(hasattr(os, 'fork'), 'Requires POSIX fork and SIGKILL')
    def test_sigkill_module_staging_preserves_inventory_and_unrelated_files(self):
        self.assert_sigkill_staging_recovery(M.core.MOD)

    @unittest.skipUnless(hasattr(os, 'fork'), 'Requires POSIX fork and SIGKILL')
    def test_sigkill_after_exchange_preserves_inventory_and_unrelated_files(self):
        self.assert_sigkill_staging_recovery(M.core.LIB, after=True)

    def assert_stalled_child_reaped(self, cause):
        fork, waitpid, monotonic = os.fork, os.waitpid, time.monotonic
        started = monotonic()
        children, waits, delivered = set(), [], []
        def capture_fork():
            child = fork()
            if child:
                children.add(child)
                if cause == 'handoff':
                    signal.raise_signal(signal.SIGINT)
            return child
        def interrupted(signum, frame):
            delivered.append(signum)
            raise KeyboardInterrupt('first interrupt' if len(delivered) == 1 else 'second interrupt')
        def observe_wait(pid, options):
            first_wait = not waits
            waits.append(pid)
            self.assertEqual(options, os.WNOHANG, 'unbounded child wait')
            if cause == 'wait' and first_wait:
                raise KeyboardInterrupt('interrupted boundary wait')
            result = waitpid(pid, options)
            if cause == 'handoff' and first_wait:
                self.assertEqual(result[0], 0, 'expected a live child at cleanup entry')
                signal.raise_signal(signal.SIGINT)
            return result
        def clock():
            # Expire only the boundary wait; cleanup keeps its real five seconds.
            return monotonic() - started + (11 if waits else 0)
        def stalled_apply(*args):
            while True:
                signal.pause()
        previous = signal.signal(signal.SIGINT, interrupted)
        try:
            with mock.patch.object(os, 'fork', side_effect=capture_fork), \
                    mock.patch.object(os, 'waitpid', side_effect=observe_wait), \
                    mock.patch.object(time, 'monotonic', side_effect=clock), \
                    mock.patch.object(M, 'apply', side_effect=stalled_apply):
                outcome = {'wait': (KeyboardInterrupt, 'interrupted boundary wait'),
                           'handoff': (KeyboardInterrupt, 'first interrupt'),
                           'deadline': (AssertionError, 'staging boundary')}[cause]
                with self.assertRaisesRegex(*outcome):
                    self.assert_sigkill_staging_recovery(M.core.LIB)
            if cause == 'handoff':
                self.assertEqual(delivered, [signal.SIGINT, signal.SIGINT])
            self.assertTrue(children)
            for child in children:
                with self.assertRaises(ChildProcessError):
                    waitpid(child, os.WNOHANG)
        finally:
            signal.signal(signal.SIGINT, previous)
            for child in children:
                try:
                    if waitpid(child, os.WNOHANG)[0]:
                        continue
                except ChildProcessError:
                    continue
                os.kill(child, signal.SIGKILL)
                deadline = monotonic() + 5
                while not waitpid(child, os.WNOHANG)[0]:
                    if monotonic() >= deadline:
                        self.fail('could not clean up the stalled test child')
                    time.sleep(.01)

    @unittest.skipUnless(hasattr(os, 'fork'), 'Requires POSIX fork and SIGKILL')
    def test_sigkill_staging_deadline_kills_and_reaps_a_stalled_child(self):
        self.assert_stalled_child_reaped('deadline')

    @unittest.skipUnless(hasattr(os, 'fork'), 'Requires POSIX fork and SIGKILL')
    def test_interrupted_staging_wait_reaps_child_and_preserves_interrupt(self):
        self.assert_stalled_child_reaped('wait')

    def test_interrupt_at_fork_and_during_cleanup_reaps_before_propagating_first(self):
        self.assert_stalled_child_reaped('handoff')

    def test_crash_child_inherits_original_mask_and_handlers(self):
        if __package__:
            from .fork_fixture import wait_for_crash
        else:
            from fork_fixture import wait_for_crash
        original = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGHUP})
        try:
            expected = signal.pthread_sigmask(signal.SIG_BLOCK, set())
            disposition = signal.getsignal(signal.SIGINT)
            def check_child():
                same_mask = signal.pthread_sigmask(signal.SIG_BLOCK, set()) == expected
                os._exit(0 if same_mask and signal.getsignal(signal.SIGINT) is disposition else 1)
            status = wait_for_crash(check_child, 'child signal state')
            self.assertEqual(os.waitstatus_to_exitcode(status), 0)
            self.assertEqual(signal.pthread_sigmask(signal.SIG_BLOCK, set()), expected)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, original)

    def test_crash_status_is_waitable_and_preserves_ignored_sigchld(self):
        if __package__:
            from .fork_fixture import wait_for_crash
        else:
            from fork_fixture import wait_for_crash
        original = signal.signal(signal.SIGCHLD, signal.SIG_IGN)
        try:
            def child():
                if signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN:
                    os.kill(os.getpid(), signal.SIGKILL)

            status = wait_for_crash(child, 'child with inherited SIGCHLD ignored')
            self.assertEqual(os.waitstatus_to_exitcode(status), -signal.SIGKILL)
            self.assertEqual(signal.getsignal(signal.SIGCHLD), signal.SIG_IGN)
        finally:
            signal.signal(signal.SIGCHLD, original)

    def test_readonly_dracut_mount_blocks_check_apply_and_rollback_before_writes(self):
        destination = self.ds['module-setup.sh'].parent
        self.assertNotEqual(destination, self.ds['datashur-maint'].parent)
        statvfs = os.statvfs
        def flags(path):
            flags = statvfs(path).f_flag
            return SimpleNamespace(f_flag=flags | os.ST_RDONLY if path == destination else flags)
        before = self.snapshot()
        with mock.patch.object(os, 'statvfs', side_effect=flags), \
                mock.patch.object(M, 'replace_file', wraps=M.replace_file) as replace:
            for action in (M.check, lambda: M.apply(self.backup)):
                with self.assertRaisesRegex(M.core.IntegrationError, 'read-only'):
                    action()
                replace.assert_not_called()
            self.assertFalse(self.backup.exists())
        self.assertEqual(self.snapshot(), before)
        M.apply(self.backup)
        installed = self.snapshot()
        journal = (self.backup / 'manifest.json').read_bytes()
        with mock.patch.object(os, 'statvfs', side_effect=flags), \
                mock.patch.object(M, 'replace_file', wraps=M.replace_file) as replace:
            with self.assertRaisesRegex(M.core.IntegrationError, 'read-only'):
                M.rollback(self.backup)
            replace.assert_not_called()
        self.assertEqual(self.snapshot(), installed)
        self.assertEqual((self.backup / 'manifest.json').read_bytes(), journal)

    def test_protected_replacement_refused_before_any_gate_or_journal(self):
        self.historical_r6_backup()
        newer = M.BACKUP_ROOT / 'next'
        before = self.snapshot()
        inodes = {p: p.stat().st_ino for p in before}
        journal = (self.backup / 'manifest.json').read_bytes()
        module = self.ds['module-setup.sh']
        for protected, flags in ((module, 0x10), (module.parent, 0x20),
                                 (M.core.LIB.parent, 0x20),
                                 (module, OSError(errno.ENOTTY, 'Unsupported ioctl'))):
            with self.subTest(path=protected, flags=flags), fixture_inode_flags(self.root, protected, flags):
                for action in (M.check, lambda: M.apply(newer)):
                    with self.assertRaises(M.core.IntegrationError) as raised:
                        action()
                    if isinstance(flags, OSError):
                        self.assertIs(raised.exception.__cause__, flags)
                        self.assertIn(f'for {protected}:', str(raised.exception))
                    else:
                        self.assertTrue(str(raised.exception).endswith(f' on {protected}.'), raised.exception)
                    self.assertEqual(self.snapshot(), before)
                    self.assertEqual({p: p.stat().st_ino for p in before}, inodes)
                    self.assertFalse(newer.exists())
                    self.assertEqual((self.backup / 'manifest.json').read_bytes(), journal)
        M.apply(newer)
        M.rollback(newer)
        self.assertEqual(self.snapshot(), before)

    def test_protected_rollback_target_leaves_journal_and_sources_intact(self):
        before = self.snapshot()
        M.apply(self.backup)
        installed = self.snapshot()
        manifest = self.backup / 'manifest.json'
        journal = manifest.read_bytes()
        module = self.ds['module-setup.sh']
        with fixture_inode_flags(self.root, module, 0x20):
            # A current installation needs no source writes.
            self.assertEqual(M.check()['state'], 'current')
            with self.assertRaises(M.core.IntegrationError) as raised:
                M.rollback(self.backup)
            self.assertIn(str(module), str(raised.exception))
            self.assertEqual(self.snapshot(), installed)
            self.assertEqual(manifest.read_bytes(), journal)
        M.rollback(self.backup)
        self.assertEqual(self.snapshot(), before)

    def test_nonexecutable_cli_refuses_upgrade_and_current_status(self):
        cli = self.ds['datashur-maint']
        for profile in ('legacy', 'current'):
            if profile == 'current':
                M.apply(self.backup)
            mode = stat.S_IMODE(cli.stat().st_mode)
            cli.chmod(0o640)
            try:
                with self.subTest(profile=profile), self.assertRaisesRegex(M.core.IntegrationError, 'executable'):
                    M.check()
                with self.assertRaisesRegex(M.core.IntegrationError, 'executable'):
                    M.apply()
            finally:
                cli.chmod(mode)

    def test_apply_staging_preflight_precedes_every_source_write(self):
        def unavailable(path):
            if path == M.core.LIB / 'payload-builder.py':
                raise M.core.IntegrationError('Staging crosses a mount boundary.')
            return path.parent
        before = {p: (p.stat().st_ino, value) for p, value in self.snapshot().items()}
        with mock.patch.object(M.core, 'staging_directory', side_effect=unavailable, create=True):
            with self.assertRaisesRegex(M.core.IntegrationError, 'mount boundary'):
                M.apply(self.backup)
        self.assertEqual(before, {p: (p.stat().st_ino, value) for p, value in self.snapshot().items()})

    @contextlib.contextmanager
    def separate_mount(self, mount_point):
        real_read_text = Path.read_text
        def fdinfo(path, *args, **kwargs):
            text = real_read_text(path, *args, **kwargs)
            if path.parent == Path('/proc/self/fdinfo'):
                target = Path(os.readlink('/proc/self/fd/' + path.name))
                if target == mount_point or mount_point in target.parents:
                    text = '\n'.join('mnt_id:\t999999999' if line.startswith('mnt_id:') else line
                                     for line in text.splitlines())
            return text
        with mock.patch.object(Path, 'read_text', fdinfo):
            yield

    def separate_library_mount(self):
        return self.separate_mount(M.core.LIB)

    def test_writable_file_mount_blocks_check_apply_and_rollback_before_gates(self):
        target = M.core.MOD / 'module-setup.sh'
        original = self.snapshot()
        with self.separate_mount(target):
            for action in (M.check, lambda: M.apply(self.backup)):
                with self.assertRaisesRegex(M.core.IntegrationError, 'file mount point'):
                    action()
            self.assertFalse(M.BACKUP_ROOT.exists())
            self.assertEqual(self.snapshot(), original)
        M.apply(self.backup)
        installed = self.snapshot()
        manifest = self.backup / 'manifest.json'
        journal = manifest.read_bytes()
        with self.separate_mount(target), mock.patch.object(M, 'replace_file', wraps=M.replace_file) as replace:
            with self.assertRaisesRegex(M.core.IntegrationError, 'file mount point'):
                M.rollback(self.backup)
            replace.assert_not_called()
        self.assertEqual(manifest.read_bytes(), journal)
        self.assertEqual(self.snapshot(), installed)
        M.rollback(self.backup)
        self.assertEqual(self.snapshot(), original)

    def installed_trial_sources(self):
        self.install_fixture('reviewed-public')
        for path, data in M.core.targets().items():
            path.write_bytes(data)

    def test_check_refuses_cross_mount_migration_without_creating_locks_or_backup(self):
        before = {p: (p.stat().st_ino, value) for p, value in self.snapshot().items()}
        with self.separate_library_mount():
            with self.assertRaisesRegex(M.core.IntegrationError, 'destination mount'):
                M.check()
        self.assertEqual(before, {p: (p.stat().st_ino, value) for p, value in self.snapshot().items()})
        self.assertFalse(M.BACKUP_ROOT.exists())
        self.assertFalse(any(p.exists() for p in M.core.LOCK_PATHS))

    def test_check_accepts_unchanged_fixed_library_on_another_mount_without_writes(self):
        self.installed_trial_sources()
        before = {p: (p.stat().st_ino, value) for p, value in self.snapshot().items()}
        with self.separate_library_mount():
            result = M.check()
        self.assertEqual(result, {'profile': 'reviewed-public', 'exitrd': 'fixed',
                                  'automatic_inclusion': False, 'state': 'upgrade-available',
                                  'files_changed': False})
        self.assertEqual(before, {p: (p.stat().st_ino, value) for p, value in self.snapshot().items()})
        self.assertFalse(M.BACKUP_ROOT.exists())
        self.assertFalse(any(p.exists() for p in M.core.LOCK_PATHS))

    def test_unchanged_fixed_library_on_another_mount_can_update_and_rollback(self):
        self.installed_trial_sources()
        before = self.snapshot()
        library_inodes = {p: p.stat().st_ino for p in M.core.LIB.iterdir()}
        with self.separate_library_mount():
            try:
                M.apply(self.backup)
                self.assertEqual(M.check()['state'], 'current')
                M.rollback(self.backup)
            except M.core.IntegrationError as exc:
                self.fail(f'Unchanged fixed library must not prevent migration or recovery: {exc}')
        self.assertEqual(before, self.snapshot())
        self.assertEqual(library_inodes, {p: p.stat().st_ino for p in M.core.LIB.iterdir()})
        self.assertEqual(json.loads((self.backup / 'manifest.json').read_bytes())['state'], 'rolled-back')

    def test_failure_after_gates_restores_with_unchanged_library_on_another_mount(self):
        self.installed_trial_sources()
        before = self.snapshot()
        real = M.replace_file
        failed = False
        def fail_once(path, data, mode, **kwargs):
            nonlocal failed
            if path == self.ds['common.sh'] and not failed:
                failed = True
                raise OSError('inert publication failure after gates')
            return real(path, data, mode, **kwargs)
        with self.separate_library_mount(), mock.patch.object(M, 'replace_file', side_effect=fail_once):
            try:
                with self.assertRaisesRegex(OSError, 'publication failure after gates'):
                    M.apply(self.backup)
            except M.core.IntegrationError as exc:
                self.fail(f'Unchanged library must not prevent recovery from the injected failure: {exc}')
        self.assertTrue(failed)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(json.loads((self.backup / 'manifest.json').read_bytes())['state'], 'rolled-back')

    def test_rollback_mount_failure_preserves_gates_and_record_then_retries_on_supported_layout(self):
        original = self.snapshot()
        M.apply(self.backup)
        record = json.loads((self.backup / 'manifest.json').read_bytes())
        record['state'] = 'applying'
        M.write_record(self.backup, record)
        for path in M.gate_paths():
            path.write_bytes(M.GATE)
        before = self.snapshot()
        manifest = (self.backup / 'manifest.json').read_bytes()
        delivery = self.root / 'saved versions' / "user's updater.py"
        with self.separate_library_mount(), mock.patch.object(M, '__file__', str(delivery)):
            with self.assertRaisesRegex(M.core.IntegrationError, 'same writable mount') as raised:
                M.rollback(self.backup)
        message = str(raised.exception)
        self.assertIn(str(M.core.LIB.parent), message)
        self.assertIn(str(M.core.LIB), message)
        self.assertIn('supports both the backup and the mount layout', message)
        command = message.split('Retry: ')[1].splitlines()[0]
        self.assertEqual(shlex.split(command), ['sudo', 'python3', '-I', str(delivery), 'rollback', str(self.backup)])
        self.assertEqual(before, self.snapshot())
        self.assertEqual(manifest, (self.backup / 'manifest.json').read_bytes())
        M.rollback(self.backup)
        self.assertEqual(original, self.snapshot())
        self.assertEqual(json.loads((self.backup / 'manifest.json').read_bytes())['state'], 'rolled-back')

    def test_unchanged_library_with_changed_mode_is_not_silently_skipped_by_rollback(self):
        self.installed_trial_sources()
        M.apply(self.backup)
        path = M.core.LIB / 'payload-builder.py'
        path.chmod(0o600)
        before = self.snapshot()
        manifest = (self.backup / 'manifest.json').read_bytes()
        with self.assertRaisesRegex(M.core.IntegrationError, 'Permissions changed'):
            M.rollback(self.backup)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(manifest, (self.backup / 'manifest.json').read_bytes())

    @contextlib.contextmanager
    def assert_dependencies_synced_before_gates_reopen(self):
        synced = set()
        real_fsync, real_replace = os.fsync, M.replace_file
        def fsync(fd):
            real_fsync(fd)
            if stat.S_ISDIR(os.fstat(fd).st_mode):
                synced.add(Path(os.readlink(f'/proc/self/fd/{fd}')))
        def replace(path, data, mode, **kwargs):
            if path in M.gate_paths() and data != M.GATE:
                self.assertLessEqual({M.core.LIB, M.core.LIB.parent}, synced,
                                     'retained dependencies must be durable before reopening entrypoints')
            return real_replace(path, data, mode, **kwargs)
        with mock.patch.object(M.os, 'fsync', side_effect=fsync), \
                mock.patch.object(M, 'replace_file', side_effect=replace):
            yield

    def test_apply_syncs_retained_library_before_reopening_gates(self):
        self.installed_trial_sources()
        with self.assert_dependencies_synced_before_gates_reopen():
            M.apply(self.backup)
        self.assertEqual(M.check()['state'], 'current')

    def test_apply_keeps_gates_closed_if_a_retained_dependency_changes(self):
        self.assert_retained_dependency_conflict_blocks_reopening(M.apply, 'applying')

    def test_explicit_rollback_keeps_gates_closed_if_a_retained_dependency_changes(self):
        self.assert_retained_dependency_conflict_blocks_reopening(M.rollback, 'rolling-back')

    def assert_retained_dependency_conflict_blocks_reopening(self, operation, expected_state):
        self.installed_trial_sources()
        source = M.core.LIB / 'payload-builder.py'
        before = self.snapshot()
        contents, mode = before[source]
        sync = M.sync_source_directories
        for change, data, permissions in (('contents', contents + b'# local note\n', mode),
                                          ('permissions', contents, 0o600)):
            backup = M.BACKUP_ROOT / change
            if operation is M.rollback:
                M.apply(backup)

            def save_local_edit(paths):
                sync(paths)
                source.write_bytes(data)
                source.chmod(permissions)

            with contextlib.redirect_stderr(io.StringIO()) as diagnostics, \
                    mock.patch.object(M, 'sync_source_directories', side_effect=save_local_edit), \
                    self.assertRaises(M.core.IntegrationError) as stopped:
                operation(backup)
            with self.subTest(change=change):
                self.assertEqual(M.load_backup(backup)['state'], expected_state)
                self.assertEqual(self.snapshot()[source], (data, permissions))
                self.assertTrue(all(p.read_bytes() == M.GATE for p in M.gate_paths()))
                message = str(stopped.exception) if operation is M.rollback else diagnostics.getvalue()
                self.assertIn(str(source), message)
            source.write_bytes(contents)
            source.chmod(mode)
            M.rollback(backup)
            self.assertEqual(self.snapshot(), before)

    def test_rollback_retry_syncs_retained_library_before_reopening_gates(self):
        before = self.snapshot()
        M.apply(self.backup)
        # The manifest sorts pathname keys; this is the last library basename.
        last_library = M.core.LIB / 'payload-builder.py'
        real_sync = M.core.fsync_publication
        def interrupt_after_rename(path, staging):
            if path == last_library:
                raise KeyboardInterrupt
            return real_sync(path, staging)
        with mock.patch.object(M.core, 'fsync_publication', side_effect=interrupt_after_rename):
            with self.assertRaises(KeyboardInterrupt):
                M.rollback(self.backup)
        for path in M.core.LIB.iterdir():
            self.assertEqual(path.read_bytes(), before[path][0])
        for path in M.gate_paths():
            self.assertEqual(path.read_bytes(), M.GATE)
        with self.assert_dependencies_synced_before_gates_reopen():
            M.rollback(self.backup)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(json.loads((self.backup / 'manifest.json').read_bytes())['state'], 'rolled-back')

    def test_slotless_rollback_retry_syncs_restored_library_before_reopening_gates(self):
        original = self.snapshot()
        M.apply(self.backup)
        record = M.load_backup(self.backup)
        record['state'] = 'rolling-back'
        M.write_record(self.backup, record)
        for path, (data, _) in original.items():
            path.write_bytes(M.GATE if path in M.gate_paths() else data)
            self.assertFalse(M.exchange_slot(path, self.backup).exists())
        with self.assert_dependencies_synced_before_gates_reopen():
            M.rollback(self.backup)
        self.assertEqual(self.snapshot(), original)
        self.assertEqual(M.load_backup(self.backup)['state'], 'rolled-back')

    def test_rollback_staging_preflight_precedes_every_source_write(self):
        M.apply(self.backup)
        def unavailable(path):
            if path == M.core.LIB / 'payload-builder.py':
                raise M.core.IntegrationError('Staging crosses a mount boundary.')
            return path.parent
        before = {p: (p.stat().st_ino, value) for p, value in self.snapshot().items()}
        with mock.patch.object(M.core, 'staging_directory', side_effect=unavailable, create=True):
            with self.assertRaisesRegex(M.core.IntegrationError, 'mount boundary'):
                M.rollback(self.backup)
        self.assertEqual(before, {p: (p.stat().st_ino, value) for p, value in self.snapshot().items()})

    def assert_late_saved_file_retained(self, operation):
        target = self.ds['common.sh']
        initial = self.snapshot()
        if operation == 'rollback':
            M.apply(self.backup)
        publish = M.replace_file
        read = M.core.trusted_bytes
        edits = []
        def save_after_read(path, *args, **kwargs):
            result = read(path, *args, **kwargs)
            if path == target and not edits:
                edited = target.with_name('editor-save')
                edited.write_bytes(b'owner edit after final read')
                edited.chmod(target.stat().st_mode & 0o777)
                edits.append(edited.stat().st_ino)
                os.replace(edited, target)
            return result
        def interleaved(path, data, mode, **kwargs):
            if path == target:
                with mock.patch.object(M.core, 'trusted_bytes', side_effect=save_after_read):
                    return publish(path, data, mode, **kwargs)
            return publish(path, data, mode, **kwargs)
        with mock.patch.object(M, 'replace_file', side_effect=interleaved):
            with self.assertRaises(M.core.IntegrationError) as stopped:
                getattr(M, operation)(self.backup)
        self.assertEqual(len(edits), 1)
        preserved, = [p for p in self.root.rglob('*') if p.is_file() and p.stat().st_ino == edits[0]]
        self.assertIn(str(preserved), str(stopped.exception))
        self.assertEqual(preserved.read_bytes(), b'owner edit after final read')
        with self.separate_mount(preserved.parent):
            with self.assertRaisesRegex(M.core.IntegrationError, 'Exchange directory is a mount point'):
                M.rollback(self.backup)
        self.assertEqual(preserved.read_bytes(), b'owner edit after final read')
        target.write_bytes(b'a second live edit')
        with self.assertRaises(M.core.IntegrationError) as retried:
            M.rollback(self.backup)
        self.assertIn(str(preserved), str(retried.exception))
        self.assertEqual(target.read_bytes(), b'a second live edit')
        self.assertEqual(preserved.read_bytes(), b'owner edit after final read')
        # Operator saves the conflict outside the exchange directory and
        # reconciles the live source with the original copy before recovery.
        protected = preserved.replace(self.root / 'saved-owner-edit')
        target.write_bytes(initial[target][0])
        M.rollback(self.backup)
        self.assertEqual(self.snapshot(), initial)
        self.assertEqual(protected.read_bytes(), b'owner edit after final read')

    def test_apply_preserves_a_file_saved_during_atomic_publication(self):
        self.assert_late_saved_file_retained('apply')

    def test_rollback_preserves_a_file_saved_during_atomic_publication(self):
        self.assert_late_saved_file_retained('rollback')

    def test_writer_holding_old_inode_can_complete_edit_after_exchange(self):
        target = self.ds['common.sh']
        initial = self.snapshot()
        with target.open('ab') as writer:
            with self.assertRaises(M.core.IntegrationError) as stopped:
                M.apply(self.backup)
            retained, = M.exchange_slot(target, self.backup).iterdir()
            self.assertIn(str(retained), str(stopped.exception))
            self.assertEqual(os.fstat(writer.fileno()).st_ino, retained.stat().st_ino)
            writer.write(b'edit completed on displaced file')
        with self.assertRaisesRegex(M.core.IntegrationError, 'Conflicting file retained'):
            M.rollback(self.backup)
        self.assertEqual(retained.read_bytes(), initial[target][0] + b'edit completed on displaced file')
        retained.rename(self.root / 'recovered-owner-file')
        M.rollback(self.backup)
        self.assertEqual(initial, self.snapshot())

    def test_unavailable_leases_stop_apply_and_rollback_before_gates(self):
        def no_lease(fd, cmd, arg=0):
            if (cmd == M.fcntl.F_SETLEASE and arg == M.fcntl.F_RDLCK
                    and self.ds['common.sh'].parent in Path(os.readlink(f'/proc/self/fd/{fd}')).parents):
                raise OSError(errno.EINVAL, 'disabled leases on one component filesystem')
            return real_fcntl(fd, cmd, arg)
        real_fcntl = M.fcntl.fcntl
        initial = self.snapshot()
        with mock.patch.object(M.fcntl, 'fcntl', side_effect=no_lease):
            with self.assertRaisesRegex(M.core.IntegrationError, 'read lease'):
                M.apply(self.backup)
        self.assertEqual(initial, self.snapshot())
        self.assertFalse(self.backup.exists())
        M.apply(self.backup)
        updated = self.snapshot()
        with mock.patch.object(M.fcntl, 'fcntl', side_effect=no_lease):
            with self.assertRaisesRegex(M.core.IntegrationError, 'read lease'):
                M.rollback(self.backup)
        self.assertEqual(updated, self.snapshot())
        self.assertEqual('applied', M.load_backup(self.backup)['state'])
        M.rollback(self.backup)
        self.assertEqual(initial, self.snapshot())

    def assert_exchange_preflight_refusal(self, failure):
        initial = self.snapshot()
        with failure(), self.assertRaisesRegex(M.core.IntegrationError, 'Cannot exchange files'):
            M.apply(self.backup)
        self.assertEqual(self.snapshot(), initial)
        self.assertFalse(self.backup.exists())
        self.assertFalse(list(self.root.rglob('.v56-r6-probe-*')))
        M.apply(self.backup)
        updated = self.snapshot()
        with failure(), self.assertRaisesRegex(M.core.IntegrationError, 'Cannot exchange files'):
            M.rollback(self.backup)
        self.assertEqual(self.snapshot(), updated)
        self.assertEqual(M.load_backup(self.backup)['state'], 'applied')
        self.assertFalse(list(self.root.rglob('.v56-r6-probe-*')))
        M.rollback(self.backup)
        self.assertEqual(self.snapshot(), initial)

    def test_second_gate_mount_lacking_exchange_is_detected_before_first_gate(self):
        unsupported = self.ds['module-setup.sh'].parent
        exchange = M.core.rename_atomic
        def fail_on_mount(source, dest, flags):
            if flags == 2 and unsupported in dest.parents:
                raise OSError(errno.EOPNOTSUPP, 'exchange unsupported on this mount')
            return exchange(source, dest, flags)
        with self.separate_mount(unsupported):
            self.assert_exchange_preflight_refusal(
                lambda: mock.patch.object(M.core, 'rename_atomic', side_effect=fail_on_mount))

    def test_libc_missing_renameat2_is_detected_before_first_gate(self):
        self.assert_exchange_preflight_refusal(lambda: mock.patch.object(M.core.ctypes, 'CDLL', return_value=object()))

    @unittest.skipUnless(hasattr(os, 'fork'), 'Requires POSIX fork and SIGKILL')
    def test_displaced_edit_survives_kill_after_exchange_and_repeated_recovery(self):
        if __package__:
            from .fork_fixture import wait_for_crash
        else:
            from fork_fixture import wait_for_crash
        target = self.ds['common.sh']
        initial = self.snapshot()
        exchange = M.core.rename_atomic
        def crash(source, dest, flags):
            if dest == target and flags == 2:
                target.write_bytes(b'editor save')
                exchange(source, dest, flags)
                os.kill(os.getpid(), signal.SIGKILL)
            return exchange(source, dest, flags)
        def apply_child():
            with mock.patch.object(M, 'processes_idle'), mock.patch.object(M.core, 'rename_atomic', side_effect=crash):
                M.apply(self.backup)
        status = wait_for_crash(apply_child, 'after exchanging an edited source')
        self.assertTrue(os.WIFSIGNALED(status))
        self.assertEqual(os.WTERMSIG(status), signal.SIGKILL)
        retained, = M.exchange_slot(target, self.backup).iterdir()
        target.write_bytes(b'second edit')
        for _ in range(2):
            with self.assertRaises(M.core.IntegrationError) as stopped:
                M.rollback(self.backup)
            self.assertIn(str(retained), str(stopped.exception))
            self.assertEqual(retained.read_bytes(), b'editor save')
            self.assertEqual(target.read_bytes(), b'second edit')
        recovered = retained.rename(self.root / 'saved-conflict')
        target.write_bytes(initial[target][0])
        real_rmdir = Path.rmdir
        def kill_before_rmdir(directory):
            if directory == retained.parent:
                os.kill(os.getpid(), signal.SIGKILL)
            return real_rmdir(directory)
        def rollback_child():
            with mock.patch.object(M, 'processes_idle'), mock.patch.object(Path, 'rmdir', kill_before_rmdir):
                M.rollback(self.backup)
        status = wait_for_crash(rollback_child, 'resuming after preserving the conflict')
        self.assertTrue(os.WIFSIGNALED(status))
        self.assertEqual(os.WTERMSIG(status), signal.SIGKILL)
        M.rollback(self.backup)
        self.assertEqual(recovered.read_bytes(), b'editor save')
        self.assertEqual(initial, self.snapshot())

    def test_rollback_refuses_later_change_before_any_write(self):
        M.apply(self.backup)
        self.ds['common.sh'].write_bytes(b'changed by owner')
        before = self.snapshot()
        with self.assertRaises(M.core.IntegrationError):
            M.rollback(self.backup)
        self.assertEqual(before, self.snapshot())

    def test_rollback_preserves_dependency_edit_after_gates_close(self):
        before = self.snapshot()
        M.apply(self.backup)
        target = self.ds['common.sh']
        installed = target.read_bytes()
        edit = b'# owner edit after the rollback preflight'
        idle = M.processes_idle
        def edit_after_gates():
            idle()
            if all(p.read_bytes() == M.GATE for p in M.gate_paths()):
                target.write_bytes(edit)
        with mock.patch.object(M, 'processes_idle', side_effect=edit_after_gates):
            with self.assertRaises(M.core.IntegrationError):
                M.rollback(self.backup)
        self.assertEqual(target.read_bytes(), edit)
        self.assertEqual(M.load_backup(self.backup)['state'], 'rolling-back')
        self.assertTrue(all(p.read_bytes() == M.GATE for p in M.gate_paths()))
        target.write_bytes(installed)
        M.rollback(self.backup)
        self.assertEqual(self.snapshot(), before)

    def test_rollback_preserves_gate_mode_changed_after_preflight(self):
        before = self.snapshot()
        M.apply(self.backup)
        target = self.ds['datashur-maint']
        installed = self.snapshot()
        original = M.write_record
        def edit_after_record(backup, record):
            original(backup, record)
            if record['state'] == 'rolling-back':
                target.chmod(0o700)
        with mock.patch.object(M, 'write_record', side_effect=edit_after_record):
            with self.assertRaises(M.core.IntegrationError):
                M.rollback(self.backup)
        self.assertEqual(self.snapshot(), {**installed, target: (installed[target][0], 0o700)})
        self.assertEqual(M.load_backup(self.backup)['state'], 'rolling-back')
        target.chmod(installed[target][1])
        M.rollback(self.backup)
        self.assertEqual(self.snapshot(), before)

    def test_rollback_checks_root_but_not_package_versions(self):
        before = self.snapshot()
        M.apply(self.backup)
        def query(argv, **kw):
            if argv[0] == 'findmnt':
                return UUIDS['DS_ROOT_UUID']
            raise AssertionError('Rollback must not require old packages')
        with mock.patch.object(M.core, 'query', side_effect=query):
            M.rollback(self.backup)
        self.assertEqual(before, self.snapshot())

    def test_populated_or_mounted_workspace_refused(self):
        for mounted in (False, True):
            with self.subTest(mounted=mounted):
                if mounted:
                    self.mount_fixture_workspace()
                else:
                    (M.core.RAM / 'inert').touch()
                before = self.snapshot()
                reason = 'workspace is mounted' if mounted else 'workspace is populated'
                with self.assertRaisesRegex(M.core.IntegrationError, reason):
                    M.apply(self.backup)
                self.assertEqual(before, self.snapshot())
                (M.core.RAM / 'inert').unlink(missing_ok=True)

    def test_dracut_or_updater_process_refused(self):
        proc = self.proc_entry(self.fixture_pid, 0, [], comm='inert')
        for command in (b'/usr/bin/dracut\x00--force\x00', b'/usr/bin/python3\x00/usr/bin/dnf\x00',
                        b'/bin/bash\x00/usr/local/sbin/datashur-maint\x00candidate\x00',
                        b'/usr/bin/python3\x00-I\x00/root/v56-exitrd-auto.py\x00enable\x00',
                        b'/usr/bin/python3\x00-I\x00/root/exitrd-r4.py\x00install\x00'):
            (proc / 'cmdline').write_bytes(command)
            (proc / 'comm').write_text('inert\n')
            with self.assertRaises(M.core.IntegrationError):
                M.apply(self.backup)
            self.assertFalse(self.backup.exists())

    def test_backup_bad_schema_or_private_permissions_refused(self):
        M.apply(self.backup)
        manifest = self.backup / 'manifest.json'
        valid = manifest.read_bytes()
        bad = json.loads(valid)
        bad['extra'] = 'untrusted'
        manifest.write_text(json.dumps(bad))
        before = self.snapshot()
        with self.assertRaises(M.core.IntegrationError):
            M.rollback(self.backup)
        self.assertEqual(before, self.snapshot())
        manifest.write_bytes(valid)
        manifest.chmod(0o644)
        with self.assertRaises(M.core.IntegrationError):
            M.rollback(self.backup)

    def test_prepublication_empty_or_staged_backup_does_not_block_retry(self):
        M.BACKUP_ROOT.mkdir(mode=0o700)
        for name in ('empty', 'staged'):
            unused = M.BACKUP_ROOT / name
            unused.mkdir(mode=0o700)
            if name == 'staged':
                partial = unused / '.v56-r6-aborted'
                partial.write_bytes(b'{partial bytes')
                partial.chmod(0o600)
        before = self.snapshot()
        self.assertEqual(M.check()['state'], 'upgrade-available')
        M.rollback(M.BACKUP_ROOT / 'empty')
        M.rollback(M.BACKUP_ROOT / 'staged')
        self.assertEqual(before, self.snapshot())
        M.apply(self.backup)
        self.assertEqual(M.check()['state'], 'current')

    def test_unexpected_prepublication_contents_are_refused(self):
        self.backup.mkdir(parents=True, mode=0o700)
        M.BACKUP_ROOT.chmod(0o700)
        (self.backup / 'foreign').write_bytes(b'unexpected')
        before = self.snapshot()
        with self.assertRaises(M.core.IntegrationError):
            M.apply()
        self.assertEqual(before, self.snapshot())

    def test_orphan_manifest_staging_symlink_is_refused(self):
        M.apply(self.backup)
        (self.backup / '.v56-r6-bad').symlink_to(self.ds['common.sh'])
        before = self.snapshot()
        with self.assertRaises(M.core.IntegrationError):
            M.rollback(self.backup)
        self.assertEqual(before, self.snapshot())

    def test_rollback_ignores_private_orphan_manifest_staging_file(self):
        before = self.snapshot()
        M.apply(self.backup)
        orphan = self.backup / '.v56-r6-deadstage'
        orphan.write_bytes(b'{partial staging bytes')
        orphan.chmod(0o600)
        M.rollback(self.backup)
        self.assertEqual(before, self.snapshot())
        self.assertTrue(orphan.exists())

    def test_late_permissions_change_prevents_rollback(self):
        M.apply(self.backup)
        self.ds['datashur-maint'].chmod(0o700)
        before = self.snapshot()
        with self.assertRaises(M.core.IntegrationError):
            M.rollback(self.backup)
        self.assertEqual(before, self.snapshot())

    def test_auto_changed_after_backup_prevents_all_rollback_writes(self):
        M.apply(self.backup)
        M.core.AUTO.write_bytes(M.core.AUTO_CONFIG)
        M.core.AUTO.chmod(0o644)
        before = self.snapshot()
        for state in ('applying', 'rolling-back', 'applied'):
            with self.subTest(state=state):
                record = M.load_backup(self.backup)
                record['state'] = state
                M.write_record(self.backup, record)
                with self.assertRaises(M.core.IntegrationError):
                    M.rollback(self.backup)
                self.assertEqual(before, self.snapshot())
                self.assertEqual(M.load_backup(self.backup)['state'], state)

    def prepared_backup(self):
        real = M.write_record
        def stop_after_prepared(path, record):
            real(path, record)
            if record['state'] == 'prepared':
                raise KeyboardInterrupt('stop before source writes are authorized')
        with mock.patch.object(M, 'write_record', side_effect=stop_after_prepared):
            with self.assertRaises(KeyboardInterrupt):
                M.apply(self.backup)

    def test_prewrite_auto_race_cancels_prepared_record_without_source_writes(self):
        before = self.snapshot()
        real = M.write_record
        def enable_after_prepared(path, record):
            real(path, record)
            if record['state'] == 'prepared':
                M.core.AUTO.write_bytes(M.core.AUTO_CONFIG)
                M.core.AUTO.chmod(0o644)
        with mock.patch.object(M, 'write_record', side_effect=enable_after_prepared), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            with self.assertRaisesRegex(M.core.IntegrationError, 'Installed state changed'):
                M.apply(self.backup)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(M.core.AUTO.read_bytes(), M.core.AUTO_CONFIG)
        self.assertEqual(M.load_backup(self.backup)['state'], 'cancelled')
        self.assertIn('CODE_UPDATE_CANCELLED', output.getvalue())
        self.assertNotIn('CODE_ROLLBACK_VERIFIED', output.getvalue())
        self.assertEqual(M.check()['state'], 'upgrade-available')

    def test_apply_preserves_gate_edit_while_publishing_applying_record(self):
        path = self.ds['datashur-maint']
        before = self.snapshot()
        # A concurrent owner can install recognized new bytes, which a
        # recovery from the initial journal would otherwise undo.
        edit = self.versions['reviewed-r6-hardened'][path]
        original = M.write_record
        def edit_after_record(backup, record):
            original(backup, record)
            if record['state'] == 'applying':
                path.write_bytes(edit)
        with mock.patch.object(M, 'write_record', side_effect=edit_after_record):
            with self.assertRaises(M.core.IntegrationError):
                M.apply(self.backup)
        self.assertEqual(self.snapshot(), {**before, path: (edit, before[path][1])})
        self.assertEqual(M.load_backup(self.backup)['state'], 'applying')
        path.write_bytes(before[path][0])
        M.rollback(self.backup)
        self.assertEqual(before, self.snapshot())

    def test_apply_preserves_dependency_mode_changed_while_staging(self):
        path = self.ds['common.sh']
        before = self.snapshot()
        wanted = self.versions['reviewed-r6-hardened'][path]
        fsync = os.fsync
        edited = False
        def edit_after_fsync(fd):
            nonlocal edited
            fsync(fd)
            if not edited and stat.S_ISREG(os.fstat(fd).st_mode):
                staged = Path('/proc/self/fd') / str(fd)
                if staged.read_bytes() == wanted:
                    path.chmod(0o600)
                    edited = True
        with mock.patch.object(M.os, 'fsync', side_effect=edit_after_fsync):
            with self.assertRaises(M.core.IntegrationError):
                M.apply(self.backup)
        self.assertTrue(edited)
        self.assertEqual((path.read_bytes(), stat.S_IMODE(path.stat().st_mode)), (before[path][0], 0o600))
        self.assertEqual(M.load_backup(self.backup)['state'], 'applying')
        path.chmod(before[path][1])
        M.rollback(self.backup)
        self.assertEqual(before, self.snapshot())

    def test_prepared_cancellation_preserves_later_owner_changes(self):
        self.prepared_backup()
        changed = self.ds['datashur-maint']
        changed.write_bytes(b'# later owner edit\n')
        changed.chmod(0o700)
        M.core.AUTO.write_bytes(b'# later owner configuration\n')
        M.core.AUTO.chmod(0o644)
        before = self.snapshot()
        with contextlib.redirect_stdout(io.StringIO()) as output:
            M.rollback(self.backup)
            M.rollback(self.backup)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(M.core.AUTO.read_bytes(), b'# later owner configuration\n')
        self.assertEqual(M.load_backup(self.backup)['state'], 'cancelled')
        self.assertIn('CODE_ALREADY_CANCELLED', output.getvalue())
        self.assertNotIn('CODE_ROLLBACK_VERIFIED', output.getvalue())

    def test_cancelled_record_retry_syncs_after_terminal_rename(self):
        self.prepared_backup()
        real = M.core.fsync_publication
        def interrupt_after_cancel_rename(path, directory):
            if path == self.backup / 'manifest.json' and json.loads(path.read_bytes())['state'] == 'cancelled':
                raise KeyboardInterrupt('terminal rename, before directory sync')
            return real(path, directory)
        with mock.patch.object(M.core, 'fsync_publication', side_effect=interrupt_after_cancel_rename):
            with self.assertRaises(KeyboardInterrupt):
                M.rollback(self.backup)
        synced = set()
        real_sync = M.core.fsync_dir
        def sync(directory):
            real_sync(directory)
            synced.add(directory)
        class Output(io.StringIO):
            def write(stream, text):
                if 'CODE_ALREADY_CANCELLED' in text:
                    self.assertIn(self.backup, synced)
                return super().write(text)
        with mock.patch.object(M.core, 'fsync_dir', side_effect=sync), contextlib.redirect_stdout(Output()) as output:
            M.rollback(self.backup)
        self.assertIn('CODE_ALREADY_CANCELLED', output.getvalue())

    def test_archive_preserves_terminal_record_and_refuses_existing_destination(self):
        before = self.snapshot()
        M.apply(self.backup)
        M.rollback(self.backup)
        manifest = (self.backup / 'manifest.json').read_bytes()
        orphan = self.backup / '.v56-r6-inert'
        orphan.write_bytes(b'preserved orphan')
        orphan.chmod(0o600)
        M.archive(self.backup)
        destination = M.ARCHIVE_ROOT / self.backup.name
        self.assertFalse(self.backup.exists())
        self.assertEqual((destination / 'manifest.json').read_bytes(), manifest)
        self.assertEqual((destination / orphan.name).read_bytes(), b'preserved orphan')
        self.assertEqual(stat.S_IMODE(destination.stat().st_mode), 0o700)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(M.check()['state'], 'upgrade-available')
        self.prepared_backup()
        M.rollback(self.backup)
        retained = (self.backup / 'manifest.json').read_bytes()
        with self.assertRaises(FileExistsError):
            M.archive(self.backup)
        self.assertEqual((self.backup / 'manifest.json').read_bytes(), retained)
        self.assertEqual((destination / 'manifest.json').read_bytes(), manifest)

    def test_cancelled_archive_preserves_later_source_edits_and_immutable_journal(self):
        cli = self.ds['datashur-maint']
        edited = b'# later owner edit, outside known profiles\n'
        expected = {**self.snapshot(), cli: (edited, 0o700)}
        real_record = M.write_record
        def edit_after_prepared(path, record):
            real_record(path, record)
            if record['state'] == 'prepared':
                cli.write_bytes(edited)
                cli.chmod(0o700)
                M.core.AUTO.write_bytes(b'# later owner automatic configuration\n')
                M.core.AUTO.chmod(0o644)
        with mock.patch.object(M, 'write_record', side_effect=edit_after_prepared):
            with self.assertRaisesRegex(M.core.IntegrationError, 'Installed state changed'):
                M.apply(self.backup)
        self.assertEqual(M.load_backup(self.backup)['state'], 'cancelled')
        self.assertEqual(self.snapshot(), expected)
        before = {p: (p.stat().st_ino, value) for p, value in self.snapshot().items()}
        auto = (M.core.AUTO.stat().st_ino, M.core.AUTO.read_bytes())
        manifest = self.backup / 'manifest.json'
        journal = (manifest.stat().st_ino, manifest.read_bytes(), stat.S_IMODE(manifest.stat().st_mode))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            M.archive(self.backup)
            M.archive(self.backup)
        archived = M.ARCHIVE_ROOT / self.backup.name / 'manifest.json'
        self.assertFalse(self.backup.exists())
        self.assertEqual((archived.stat().st_ino, archived.read_bytes(), stat.S_IMODE(archived.stat().st_mode)), journal)
        self.assertEqual({p: (p.stat().st_ino, value) for p, value in self.snapshot().items()}, before)
        self.assertEqual((M.core.AUTO.stat().st_ino, M.core.AUTO.read_bytes()), auto)
        self.assertIn('CODE_BACKUP_ARCHIVED', output.getvalue())
        self.assertIn('CODE_BACKUP_ALREADY_ARCHIVED', output.getvalue())

    def test_cancelled_archive_still_rejects_unknown_backup_target_inventory(self):
        self.prepared_backup()
        M.rollback(self.backup)
        record = M.load_backup(self.backup)
        record['files'][str(self.ds['datashur-maint'])]['new_sha256'] = '0' * 64
        M.write_record(self.backup, record)
        journal = (self.backup / 'manifest.json').read_bytes()
        with self.assertRaisesRegex(M.core.IntegrationError, 'Backup targets do not match'):
            M.archive(self.backup)
        self.assertEqual((self.backup / 'manifest.json').read_bytes(), journal)
        self.assertFalse(M.ARCHIVE_ROOT.exists())

    def test_archive_refuses_pending_journals(self):
        self.prepared_backup()
        for state in ('prepared', 'applying', 'rolling-back'):
            with self.subTest(state=state):
                record = M.load_backup(self.backup)
                record['state'] = state
                M.write_record(self.backup, record)
                with self.assertRaises(M.core.IntegrationError):
                    M.archive(self.backup)
                self.assertTrue(self.backup.exists())
                self.assertFalse(M.ARCHIVE_ROOT.exists())

    def test_archive_refuses_genuinely_applied_migration(self):
        before = self.snapshot()
        M.apply(self.backup)
        installed = self.snapshot()
        journal = self.backup / 'manifest.json'
        record = journal.read_bytes()
        self.assertNotEqual(before, installed)
        self.assertEqual(json.loads(record)['state'], 'applied')
        with self.assertRaisesRegex(M.core.IntegrationError, 'Finish active migrations'):
            M.archive(self.backup)
        self.assertEqual(self.snapshot(), installed)
        self.assertEqual(journal.read_bytes(), record)
        self.assertFalse(M.ARCHIVE_ROOT.exists())

    def test_archive_earlier_rollback_after_second_profile_migration(self):
        M.apply(self.backup)
        M.rollback(self.backup)
        manifest = self.backup / 'manifest.json'
        original = (manifest.stat().st_ino, manifest.read_bytes())

        self.install_fixture('reviewed-public')
        self.ds['datashur-maint'].chmod(0o700)
        M.core.AUTO.write_bytes(M.core.AUTO_CONFIG)
        M.core.AUTO.chmod(0o644)
        later = M.BACKUP_ROOT / 'later-profile'
        M.apply(later)
        with self.assertRaisesRegex(M.core.IntegrationError, 'Finish active migrations'):
            M.archive(self.backup)
        M.rollback(later)
        before = self.snapshot()
        self.assertEqual(M.check()['profile'], 'reviewed-public')
        with self.assertRaisesRegex(M.core.IntegrationError, 'Automatic inclusion changed'):
            M.rollback(self.backup)
        with mock.patch.object(M.core, 'query', return_value=UUIDS['DS_BOOT_UUID']):
            with self.assertRaisesRegex(M.core.IntegrationError, 'different root filesystem'):
                M.archive(self.backup)
        self.assertEqual((manifest.stat().st_ino, manifest.read_bytes()), original)
        M.archive(self.backup)
        M.archive(self.backup)
        archived = M.ARCHIVE_ROOT / self.backup.name / 'manifest.json'
        self.assertEqual((archived.stat().st_ino, archived.read_bytes()), original)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(M.core.AUTO.read_bytes(), M.core.AUTO_CONFIG)
        M.archive(later)
        self.assertFalse(any(M.BACKUP_ROOT.iterdir()))

    def test_busy_archive_falls_back_only_for_a_mounted_backup(self):
        self.prepared_backup()
        M.rollback(self.backup)
        manifest = self.backup / 'manifest.json'
        original = (manifest.stat().st_ino, manifest.read_bytes())
        retained = self.backup / M.RETAINED_MANIFEST
        rename = M.core.rename_no_replace
        def busy_directory(source, target):
            if source == self.backup:
                raise OSError(errno.EBUSY, 'busy directory')
            rename(source, target)
        with mock.patch.object(M.core, 'rename_no_replace', side_effect=busy_directory):
            with self.assertRaises(OSError) as caught:
                M.archive(self.backup)
            self.assertEqual(caught.exception.errno, errno.EBUSY)
            self.assertFalse(retained.exists())
            self.assertEqual((manifest.stat().st_ino, manifest.read_bytes()), original)

            # A bind mount can share its parent's device but has a distinct mount ID.
            mount_id = M.core.mount_identity
            def with_bind(path, *, directory=False):
                dev, ident = mount_id(path, directory=directory)
                return (dev, 'synthetic-bind-id') if path == self.backup else (dev, ident)
            with mock.patch.object(M.core, 'mount_identity', side_effect=with_bind):
                M.archive(self.backup)
                M.archive(self.backup)
        self.assertFalse(manifest.exists())
        self.assertFalse((M.ARCHIVE_ROOT / self.backup.name).exists())
        self.assertEqual((retained.stat().st_ino, retained.read_bytes()), original)

    def interrupt_in_place_archive(self):
        rename = M.core.rename_no_replace
        def cross_mount_then_interrupt(source, target):
            if source == self.backup:
                raise OSError(errno.EXDEV, 'cross mount')
            rename(source, target)
            raise KeyboardInterrupt('after local rename, before directory sync')
        with mock.patch.object(M.core, 'rename_no_replace', side_effect=cross_mount_then_interrupt):
            with self.assertRaises(KeyboardInterrupt):
                M.archive(self.backup)

    def test_apply_syncs_interrupted_in_place_archive_before_starting_migration(self):
        M.apply(self.backup)
        M.rollback(self.backup)
        self.interrupt_in_place_archive()
        second = M.BACKUP_ROOT / 'after-in-place-archive'
        before = self.snapshot()
        sync_dir = M.core.fsync_dir
        def fail_archive_sync(directory):
            if directory == self.backup:
                raise OSError('inert archive sync failure')
            sync_dir(directory)
        with mock.patch.object(M.core, 'fsync_dir', side_effect=fail_archive_sync):
            self.assertEqual(M.check()['state'], 'upgrade-available')
            with self.assertRaisesRegex(OSError, 'inert archive sync failure'):
                M.apply(second)
        self.assertFalse(second.exists())
        self.assertEqual(before, self.snapshot())
        M.apply(second)
        self.assertEqual(M.load_backup(second)['state'], 'applied')
        self.assertEqual(M.load_backup(self.backup, retained=True)['state'], 'rolled-back')

    def test_apply_rejects_nonterminal_retained_manifest(self):
        self.prepared_backup()
        (self.backup / 'manifest.json').rename(self.backup / M.RETAINED_MANIFEST)
        second = M.BACKUP_ROOT / 'after-invalid-archive'
        with self.assertRaisesRegex(M.core.IntegrationError, 'terminal'):
            M.apply(second)
        self.assertFalse(second.exists())

    def test_cross_mount_archive_retry_after_rename_preserves_journal_and_staging(self):
        self.prepared_backup()
        M.rollback(self.backup)
        manifest = self.backup / 'manifest.json'
        original = (manifest.stat().st_ino, manifest.read_bytes())
        retained = self.backup / '.v56-r6-archived-manifest'
        unrelated = self.backup / '.v56-r6-owner'
        unrelated.write_bytes(b'owner staging')
        unrelated.chmod(0o600)
        self.interrupt_in_place_archive()
        self.assertFalse(manifest.exists())
        self.assertEqual((retained.stat().st_ino, retained.read_bytes()), original)
        self.assertIsNone(M.load_backup(self.backup))
        sync_dir = M.core.fsync_dir
        def fail_sync(directory):
            if directory == self.backup:
                raise OSError('inert directory sync failure')
            sync_dir(directory)
        with mock.patch.object(M.core, 'fsync_dir', side_effect=fail_sync), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            with self.assertRaisesRegex(OSError, 'directory sync failure'):
                M.archive(self.backup)
        self.assertNotIn('CODE_BACKUP_ALREADY_ARCHIVED', output.getvalue())
        with mock.patch.object(M.core, 'fsync_dir', wraps=M.core.fsync_dir) as sync, \
                contextlib.redirect_stdout(io.StringIO()) as output:
            M.archive(self.backup)
        sync.assert_any_call(self.backup)
        self.assertIn('CODE_BACKUP_ALREADY_ARCHIVED', output.getvalue())
        self.assertIn(str(retained), output.getvalue())
        self.assertEqual(unrelated.read_bytes(), b'owner staging')

    def test_cross_mount_archive_refuses_collisions_in_both_locations(self):
        self.prepared_backup()
        M.rollback(self.backup)
        retained = self.backup / '.v56-r6-archived-manifest'
        dest = M.ARCHIVE_ROOT / self.backup.name
        M.ARCHIVE_ROOT.mkdir(mode=0o700)
        original = (self.backup / 'manifest.json').read_bytes()
        rename = M.core.rename_no_replace
        def cross_mount(source, target):
            if source == self.backup:
                raise OSError(errno.EXDEV, 'cross mount')
            rename(source, target)
        for collision in (dest, retained):
            collision.write_bytes(b'preserve me')
            collision.chmod(0o600)
            with self.subTest(collision=collision), mock.patch.object(M.core, 'rename_no_replace', side_effect=cross_mount):
                with self.assertRaises((FileExistsError, M.core.IntegrationError)):
                    M.archive(self.backup)
                self.assertEqual(collision.read_bytes(), b'preserve me')
                self.assertEqual((self.backup / 'manifest.json').read_bytes(), original)
            collision.unlink()

    def test_archive_retry_syncs_both_directories_after_rename(self):
        self.prepared_backup()
        M.rollback(self.backup)
        destination = M.ARCHIVE_ROOT / self.backup.name
        real_rename = M.core.rename_no_replace
        def interrupted_rename(source, target):
            real_rename(source, target)
            raise KeyboardInterrupt('renamed before either parent sync')
        with mock.patch.object(M.core, 'rename_no_replace', side_effect=interrupted_rename):
            with self.assertRaises(KeyboardInterrupt):
                M.archive(self.backup)
        self.assertTrue(destination.exists())
        synced = set()
        real_sync = M.core.fsync_dir
        def sync(directory):
            real_sync(directory)
            synced.add(directory)
        class Output(io.StringIO):
            def write(stream, text):
                if 'CODE_BACKUP_ALREADY_ARCHIVED' in text:
                    self.assertTrue({M.BACKUP_ROOT, M.ARCHIVE_ROOT} <= synced)
                return super().write(text)
        with mock.patch.object(M.core, 'fsync_dir', side_effect=sync), contextlib.redirect_stdout(Output()) as output:
            M.archive(self.backup)
        self.assertIn('CODE_BACKUP_ALREADY_ARCHIVED', output.getvalue())

    def test_noncurrent_root_prevents_all_rollback_writes(self):
        M.apply(self.backup)
        before = self.snapshot()
        with mock.patch.object(M.core, 'query', return_value=UUIDS['DS_BOOT_UUID']):
            with self.assertRaises(M.core.IntegrationError):
                M.rollback(self.backup)
        self.assertEqual(before, self.snapshot())

    def test_apply_allocates_unique_private_backup_and_prints_recovery(self):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            M.apply()
        paths = list(M.BACKUP_ROOT.iterdir())
        self.assertEqual(len(paths), 1)
        self.assertEqual(stat.S_IMODE(paths[0].stat().st_mode), 0o700)
        recovery = next(line for line in output.getvalue().splitlines() if line.startswith('RECOVERY: '))
        self.assertEqual(shlex.split(recovery)[-2:], ['rollback', str(paths[0])])
        self.assertEqual(stat.S_IMODE((paths[0] / 'manifest.json').stat().st_mode), 0o600)

    def test_recovery_command_quotes_absolute_actual_delivery_and_backup(self):
        delivery = self.root / 'release with spaces' / "v56 maint's r6.py"
        backup_root = self.root / 'backups with spaces'
        for index, invocation in enumerate((str(delivery), os.path.relpath(delivery))):
            with self.subTest(invocation=invocation), \
                    mock.patch.object(M, '__file__', invocation), \
                    mock.patch.object(M, 'BACKUP_ROOT', backup_root), \
                    mock.patch.object(M.sys, 'argv', ['test-runner-is-not-the-delivery.py']), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                backup = backup_root / ('quoted-journal-' + str(index))
                M.apply(backup)
                try:
                    commands = [line.removeprefix('RECOVERY: ') for line in output.getvalue().splitlines()
                                if line.startswith('RECOVERY: ')]
                    self.assertEqual(len(commands), 1)
                    self.assertEqual(shlex.split(commands[0]),
                                     ['sudo', 'python3', '-I', str(delivery), 'rollback', str(backup)])
                    self.assertIn(shlex.quote(str(delivery)), commands[0])
                    self.assertIn(shlex.quote(str(backup)), commands[0])
                finally:
                    M.rollback(backup)

    def test_gate_aborts_when_sourced_by_dracut(self):
        gate = self.root / 'inert-module-setup.sh'
        gate.write_bytes(M.GATE)
        result = subprocess.run(['/bin/bash', '-c', 'if source "$1"; then :; fi; printf wrong',
                                 'gate-driver', str(gate)], env={'PATH': os.defpath, 'LC_ALL': 'C'},
                                capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 1)
        self.assertIn(b'code migration incomplete; run the recorded rollback before building.', result.stderr)
        self.assertNotIn(b'wrong', result.stdout)


class StandaloneDeliveryTests(unittest.TestCase):
    def test_checked_in_updater_matches_generator(self):
        generator = BASE / 'make-local-delivery.py'
        self.assertTrue(generator.exists(), 'Standalone local-delivery generator missing')
        spec = importlib.util.spec_from_file_location('local_delivery_builder', generator)
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        source = builder.build()
        self.assertEqual(source.encode('utf-8'), (BASE / 'v56-maint-r6.py').read_bytes(),
                         'Checked-in standalone delivery is stale; run make-local-delivery.py')

    def test_embedded_delivery_loads_without_package_or_installed_sources(self):
        probe = """\
import json
import runpy

delivery = runpy.run_path('v56-maint-r6.py')
core = delivery['core']
print(json.dumps({'exitrd': core.FILES, 'datashur': delivery['DATASHUR_FILES'],
                  'profiles': core.BASELINE_PROFILES}))
"""
        with tempfile.TemporaryDirectory() as isolated:
            shutil.copyfile(BASE / 'v56-maint-r6.py', Path(isolated) / 'v56-maint-r6.py')
            result = subprocess.run([sys.executable, '-I', '-S', '-B', '-c', probe], cwd=isolated,
                                    capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        inventory = json.loads(result.stdout)
        self.assertEqual({name: data.encode('utf-8') for name, data in inventory['exitrd'].items()},
                         {name: (BASE / 'exitrd' / name).read_bytes() for name in M.OLD_EXITRD_HASHES})
        self.assertEqual({name: data.encode('utf-8') for name, data in inventory['datashur'].items()},
                         {p.name: p.read_bytes() for p in (BASE / 'datashur').iterdir() if p.is_file()})
        self.assertEqual(inventory['profiles'],
                         json.loads((BASE / 'baseline-profiles.json').read_bytes()))


if __name__ == '__main__':
    unittest.main()
