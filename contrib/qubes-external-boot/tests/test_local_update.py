"""Migration tests use inert source files, real replacements and real flock."""
import base64
import contextlib
import fcntl
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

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
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        ds = {name: self.root / 'datashur' / name for name in
              ('common.sh', 'datashur-maint', 'module-setup.sh', '99-datashur-maint.conf')}
        self.ds = ds
        self.proc = self.root / 'proc'
        (self.proc / 'self').mkdir(parents=True)
        (self.proc / 'self' / 'mountinfo').write_text('')
        for name, value in {'LIB': self.root / 'exitrd-lib', 'MOD': self.root / 'exitrd-mod',
                            'AUTO': self.root / 'autoconf', 'RAM': self.root / 'ram',
                            'COMMON': ds['common.sh'],
                            'BASELINE_PATHS': frozenset(str(p) for n, p in ds.items() if n != 'common.sh'),
                            'LOCK_PATHS': (self.root / 'maint.lock', self.root / 'exitrd.lock')}.items():
            self.stack.enter_context(mock.patch.object(M.core, name, value))
        self.stack.enter_context(mock.patch.object(M, 'DS_TARGETS', ds))
        self.stack.enter_context(mock.patch.object(M, 'BACKUP_ROOT', self.root / 'backups'))
        self.stack.enter_context(mock.patch.object(M, 'PROC', self.proc))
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
        placeholders = ''.join(f"{n}='<{n}>'\n" for n in UUIDS)
        self.versions = {}
        for profile, tag in [('original-v56', 'old'), ('reviewed-public', 'public'), ('reviewed-r6', 'fixed')]:
            sources = {n: '# inert ' + tag + ' ' + n + '\n' for n in ds}
            sources['common.sh'] = placeholders + '# inert ' + tag + '\n'
            self.versions[profile] = {ds[n]: self.instantiate(s) for n, s in sources.items()}
            if tag == 'fixed':
                self.stack.enter_context(mock.patch.object(M, 'DATASHUR_FILES', sources))
        profiles = []
        for name, files in self.versions.items():
            norm, _ = M.core.normalize_common(files[ds['common.sh']])
            profiles.append({'name': name, 'common_sha256': digest(norm),
                             'files': {str(p): digest(b) for p, b in files.items() if p != ds['common.sh']}})
        self.stack.enter_context(mock.patch.object(M.core, 'BASELINE_PROFILES', profiles))
        self.install_fixture('original-v56')
        self.backup = M.BACKUP_ROOT / 'inert-test'

    def proc_entry(self, pid, parent, argv, comm='python3', start='123'):
        directory = self.proc / str(pid)
        directory.mkdir(exist_ok=True)
        (directory / 'stat').write_text(f'{pid} ({comm}) R {parent} ' + '0 ' * 17 + start + '\n')
        (directory / 'comm').write_text(comm + '\n')
        (directory / 'cmdline').write_bytes(b'\0'.join(argv) + b'\0')
        executable = directory / 'exe'
        executable.unlink(missing_ok=True)
        executable.symlink_to('/usr/bin/' + comm)
        return directory

    def test_own_sudo_ancestors_are_accepted_but_other_invocation_is_refused(self):
        self.proc_entry(os.getpid(), 55551, [b'python3', b'-I', b'/root/v56-maint-r6.py'])
        self.proc_entry(55551, 55552, [b'sudo', b'python3', b'-I', b'/root/v56-maint-r6.py'], comm='sudo')
        self.proc_entry(55552, 0, [b'bash'], comm='bash')
        M.idle()
        other = self.proc_entry(55553, 55552, [b'sudo', b'python3', b'-I', b'/root/v56-maint-r6.py'], comm='sudo')
        with self.assertRaises(M.core.IntegrationError):
            M.idle()
        for p in other.iterdir():
            p.unlink()
        other.rmdir()
        M.apply(self.backup)
        M.rollback(self.backup)

    def test_actual_dracut_or_dnf_ancestor_still_blocks_apply(self):
        self.proc_entry(os.getpid(), 55557, [b'/usr/bin/python3', b'-I', b'/root/v56-maint-r6.py'])
        for argv, comm in (([b'bash', b'/usr/bin/dracut'], 'bash'),
                           ([b'python3', b'/usr/bin/dnf'], 'python3')):
            with self.subTest(argv=argv):
                self.proc_entry(55557, 0, argv, comm=comm)
                before = self.snapshot()
                with self.assertRaises(M.core.IntegrationError):
                    M.apply(self.backup)
                self.assertEqual(before, self.snapshot())
                self.assertFalse(self.backup.exists())

    def test_ancestor_with_sudo_arguments_but_other_executable_is_not_exempt(self):
        self.proc_entry(os.getpid(), 55558, [b'/usr/bin/python3', b'-I', b'/root/v56-maint-r6.py'])
        wrapper = self.proc_entry(55558, 0, [b'sudo', b'python3', b'-I', b'/root/v56-maint-r6.py'], comm='sudo')
        (wrapper / 'exe').unlink()
        (wrapper / 'exe').symlink_to('/usr/bin/bash')
        with self.assertRaises(M.core.IntegrationError):
            M.idle()

    def populate_fixture_workspace(self):
        inert = M.core.RAM / 'inert-maintenance-data'
        inert.write_bytes(b'preserve the existing in-memory maintenance data')
        mountinfo = self.proc / 'self/mountinfo'
        mountinfo.write_text(f'1 2 0:3 / {M.core.RAM} rw - tmpfs tmpfs rw\n')
        return inert, inert.read_bytes(), mountinfo, mountinfo.read_bytes()

    def test_prepare_race_recovers_code_without_touching_populated_mounted_ram(self):
        before = self.snapshot()
        real = M.replace_file
        workspace = None
        def prepare_finishes(path, data, mode):
            nonlocal workspace
            result = real(path, data, mode)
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
        def killed_after_gates(path, data, mode):
            result = real(path, data, mode)
            if path == M.core.MOD / 'module-setup.sh' and data == M.GATE:
                raise PowerLoss()
            return result
        with mock.patch.object(M, 'replace_file', side_effect=killed_after_gates):
            with self.assertRaises(PowerLoss):
                M.apply(self.backup)
        inert, content, mountinfo, mounts = self.populate_fixture_workspace()
        active = self.proc_entry(55559, 0, [b'bash', b'/usr/local/sbin/datashur-maint', b'prepare'], comm='bash')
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
        self.proc_entry(55556, 0, [b'python3', b'-O', b'/root/exitrd-r4.py'])
        with self.assertRaises(M.core.IntegrationError):
            M.idle()

    def test_noncommand_filename_argument_is_not_a_busy_process(self):
        self.proc_entry(55554, 0, [b'/usr/bin/cat', b'/root/v56-maint-r6.py'], comm='cat')
        M.idle()

    def test_non_utf8_comm_does_not_block_unrelated_process(self):
        process = self.proc_entry(55559, 0, [b'/usr/bin/sleep', b'1'], comm='sleep')
        (process / 'comm').write_bytes(b'worker-\xff\n')
        M.idle()

    def test_non_utf8_comm_does_not_hide_busy_command(self):
        process = self.proc_entry(55559, 0, [b'/usr/bin/python3', b'/usr/bin/dnf'])
        (process / 'comm').write_bytes(b'worker-\xff\n')
        with self.assertRaisesRegex(M.core.IntegrationError, 'active'):
            M.idle()

    def test_non_utf8_ancestor_name_preserves_process_identity(self):
        self.proc_entry(os.getpid(), 55560, [b'python3', b'-I', b'/root/v56-maint-r6.py'])
        process = self.proc_entry(55560, 0, [b'bash'], comm='bash', start='456')
        (process / 'stat').write_bytes(b'55560 (shell-\xff) R 0 ' + b'0 ' * 17 + b'456\n')
        self.assertEqual(M.process_identity(55560), (0, '456'))
        M.idle()

    def test_malformed_process_identity_is_still_refused(self):
        process = self.proc_entry(55560, 0, [b'bash'], comm='bash')
        for fields in (b'R 0', b'R invalid ' + b'0 ' * 17 + b'456',
                       b'R 0 ' + b'0 ' * 17 + b'invalid'):
            with self.subTest(fields=fields):
                (process / 'stat').write_bytes(b'55560 (shell) ' + fields + b'\n')
                with self.assertRaises(M.core.IntegrationError):
                    M.process_identity(55560)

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
        for profile, fixed in [('original-v56', True), ('reviewed-public', True), ('reviewed-r6', False)]:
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
        def trace(path, data, mode):
            if path in self.snapshot():
                events.append((path, data))
            return real(path, data, mode)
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
        def launch(path, data, mode):
            nonlocal entrant
            result = real(path, data, mode)
            if path == M.core.MOD / 'module-setup.sh' and data == M.GATE and entrant is None:
                entrant = self.proc_entry(55555, 0, [b'bash', b'/usr/local/sbin/datashur-maint', b'candidate'], comm='bash')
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

    def test_apply_cannot_create_second_active_transaction_after_manual_restore(self):
        M.apply(self.backup)
        self.install_fixture('original-v56')
        before = self.snapshot()
        second = M.BACKUP_ROOT / 'second'
        with self.assertRaises(M.core.IntegrationError):
            M.apply(second)
        self.assertFalse(second.exists())
        self.assertEqual(before, self.snapshot())
        M.rollback(self.backup)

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

    def test_old_and_public_upgrade_preserving_uuid_modes_and_auto(self):
        for profile in ('original-v56', 'reviewed-public'):
            with self.subTest(profile=profile):
                self.install_fixture(profile)
                M.core.AUTO.write_bytes(M.core.AUTO_CONFIG)
                M.core.AUTO.chmod(0o644)
                before = self.snapshot()
                backup = M.BACKUP_ROOT / profile
                M.apply(backup)
                for p, b in self.versions['reviewed-r6'].items():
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

    def test_lock_prevents_update_and_lock_inode_survives(self):
        lock = M.core.LOCK_PATHS[0]
        lock.touch(mode=0o600)
        inode = lock.stat().st_ino
        before = self.snapshot()
        with lock.open('wb') as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(M.core.IntegrationError):
                M.apply(self.backup)
        self.assertEqual(before, self.snapshot())
        M.apply(self.backup)
        M.rollback(self.backup)
        self.assertEqual(lock.stat().st_ino, inode)

    def test_partial_failure_automatically_restores_all_bytes_and_modes(self):
        before = self.snapshot()
        real = M.replace_file
        calls = 0
        def fail_once(path, data, mode):
            nonlocal calls
            calls += 1
            if calls == 8:
                raise OSError('inert disk failure')
            return real(path, data, mode)
        with mock.patch.object(M, 'replace_file', side_effect=fail_once):
            with self.assertRaises(OSError):
                M.apply(self.backup)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(json.loads((self.backup / 'manifest.json').read_bytes())['state'], 'rolled-back')

    def test_killed_apply_leaves_gates_and_explicit_rollback_recovers(self):
        before = self.snapshot()
        real = M.replace_file
        calls = 0
        class PowerLoss(BaseException):
            pass
        def killed(path, data, mode):
            nonlocal calls
            calls += 1
            if calls == 6:
                raise PowerLoss()
            return real(path, data, mode)
        with mock.patch.object(M, 'replace_file', side_effect=killed):
            with self.assertRaises(PowerLoss):
                M.apply(self.backup)
        with self.assertRaises(M.core.IntegrationError):
            M.check()
        for path in M.gate_paths():
            self.assertEqual(path.read_bytes(), M.GATE)
        M.rollback(self.backup)
        self.assertEqual(before, self.snapshot())

    def assert_sigkill_staging_recovery(self, directory):
        neighbor = self.root / '.v56-r6-owner-file'
        neighbor.write_bytes(b'Unrelated owner file: preserve this exact object.\n')
        unrelated = (neighbor.stat().st_ino, neighbor.read_bytes())
        before = self.snapshot()
        child = os.fork()
        if child == 0:
            real_replace = M.os.replace
            def kill_before_publication(source, destination):
                if destination.parent == directory:
                    os.kill(os.getpid(), signal.SIGKILL)
                return real_replace(source, destination)
            try:
                # The fixture's /proc contains the parent PID only. All
                # source writes, locks, fsyncs and the kill remain real.
                with mock.patch.object(M, 'processes_idle'), mock.patch.object(
                        M.os, 'replace', side_effect=kill_before_publication):
                    M.apply(self.backup)
            finally:
                os._exit(99)
        _, status = os.waitpid(child, 0)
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
    def separate_library_mount(self):
        real_read_text = Path.read_text
        def fdinfo(path, *args, **kwargs):
            text = real_read_text(path, *args, **kwargs)
            if path.parent == Path('/proc/self/fdinfo'):
                target = Path(os.readlink('/proc/self/fd/' + path.name))
                if target == M.core.LIB:
                    text = '\n'.join('mnt_id:\t999999999' if line.startswith('mnt_id:') else line
                                     for line in text.splitlines())
            return text
        with mock.patch.object(Path, 'read_text', fdinfo):
            yield

    def installed_trial_sources(self):
        self.install_fixture('reviewed-public')
        for path, data in M.core.targets().items():
            path.write_bytes(data)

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
        def fail_once(path, data, mode):
            nonlocal failed
            if path == self.ds['common.sh'] and not failed:
                failed = True
                raise OSError('inert publication failure after gates')
            return real(path, data, mode)
        with self.separate_library_mount(), mock.patch.object(M, 'replace_file', side_effect=fail_once):
            try:
                with self.assertRaisesRegex(OSError, 'publication failure after gates'):
                    M.apply(self.backup)
            except M.core.IntegrationError as exc:
                self.fail(f'Unchanged library must not prevent recovery from the injected failure: {exc}')
        self.assertTrue(failed)
        self.assertEqual(before, self.snapshot())
        self.assertEqual(json.loads((self.backup / 'manifest.json').read_bytes())['state'], 'rolled-back')

    def test_legacy_rollback_mount_failure_preserves_gates_and_record_with_recovery_advice(self):
        M.apply(self.backup)
        record = json.loads((self.backup / 'manifest.json').read_bytes())
        record['state'] = 'applying'
        M.write_record(self.backup, record)
        for path in M.gate_paths():
            path.write_bytes(M.GATE)
        before = self.snapshot()
        manifest = (self.backup / 'manifest.json').read_bytes()
        with self.separate_library_mount():
            with self.assertRaisesRegex(M.core.IntegrationError, 'saved older updater') as raised:
                M.rollback(self.backup)
        self.assertIn('rollback ' + str(self.backup), str(raised.exception))
        self.assertEqual(before, self.snapshot())
        self.assertEqual(manifest, (self.backup / 'manifest.json').read_bytes())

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
        def replace(path, data, mode):
            if path in M.gate_paths() and data != M.GATE:
                self.assertLessEqual({M.core.LIB, M.core.LIB.parent}, synced,
                                     'retained dependencies must be durable before reopening entrypoints')
            return real_replace(path, data, mode)
        with mock.patch.object(M.os, 'fsync', side_effect=fsync), \
                mock.patch.object(M, 'replace_file', side_effect=replace):
            yield

    def test_apply_syncs_retained_library_before_reopening_gates(self):
        self.installed_trial_sources()
        with self.assert_dependencies_synced_before_gates_reopen():
            M.apply(self.backup)
        self.assertEqual(M.check()['state'], 'current')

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

    def test_rollback_refuses_later_change_before_any_write(self):
        M.apply(self.backup)
        self.ds['common.sh'].write_bytes(b'changed by owner')
        before = self.snapshot()
        with self.assertRaises(M.core.IntegrationError):
            M.rollback(self.backup)
        self.assertEqual(before, self.snapshot())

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
                    (self.proc / 'self' / 'mountinfo').write_text(f'1 2 0:3 / {M.core.RAM} rw - tmpfs tmpfs rw\n')
                else:
                    (M.core.RAM / 'inert').touch()
                before = self.snapshot()
                with self.assertRaises(M.core.IntegrationError):
                    M.apply(self.backup)
                self.assertEqual(before, self.snapshot())
                (M.core.RAM / 'inert').unlink(missing_ok=True)

    def test_dracut_or_updater_process_refused(self):
        proc = self.proc / '99999'
        proc.mkdir()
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
        with self.assertRaises(M.core.IntegrationError):
            M.rollback(self.backup)
        self.assertEqual(before, self.snapshot())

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
        self.assertIn('rollback ' + str(paths[0]), output.getvalue())
        self.assertEqual(stat.S_IMODE((paths[0] / 'manifest.json').stat().st_mode), 0o600)

    def test_gate_aborts_when_sourced_by_dracut(self):
        import subprocess
        result = subprocess.run(['/bin/bash', '-c', M.GATE.decode() + '\nprintf wrong'], capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn(b'wrong', result.stdout)


class StandaloneDeliveryTests(unittest.TestCase):
    def test_embedded_delivery_loads_without_package_or_installed_sources(self):
        generator = BASE / 'make-local-delivery.py'
        self.assertTrue(generator.exists(), 'Standalone local-delivery generator missing')
        spec = importlib.util.spec_from_file_location('local_delivery_builder', generator)
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        source = builder.build()
        self.assertEqual(source.encode('utf-8'), (BASE / 'v56-maint-r6.py').read_bytes(),
                         'Checked-in standalone delivery is stale; run make-local-delivery.py')
        namespace = {'__name__': 'standalone_inert_import', '__file__': '/nonexistent/v56-maint-r6.py'}
        exec(compile(source, namespace['__file__'], 'exec'), namespace)
        self.assertEqual(namespace['core'].FILES,
                         {p.name: p.read_text() for p in (BASE / 'exitrd').iterdir()
                          if p.name in namespace['OLD_EXITRD_HASHES']})
        self.assertEqual(namespace['DATASHUR_FILES'],
                         {p.name: p.read_text() for p in (BASE / 'datashur').iterdir() if p.is_file()})
        self.assertEqual(namespace['core'].BASELINE_PROFILES,
                         json.loads((BASE / 'baseline-profiles.json').read_bytes()))


if __name__ == '__main__':
    unittest.main()
