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

    def test_mixed_nine_file_profiles_refused_before_backup(self):
        for profile, fixed in [('original-v56', True), ('reviewed-public', True), ('reviewed-r6', False)]:
            with self.subTest(profile=profile):
                self.install_fixture(profile)
                if fixed:
                    for p, b in M.core.targets().items():
                        p.write_bytes(b)
                before = self.snapshot()
                with self.assertRaises(M.core.IntegrationError):
                    M.apply(self.backup)
                self.assertEqual(before, self.snapshot())
                self.assertFalse(self.backup.exists())

    def test_mixed_nine_file_backup_refused_before_restore(self):
        M.apply(self.backup)
        manifest = self.backup / 'manifest.json'
        record = json.loads(manifest.read_bytes())
        for p, b in M.core.targets().items():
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
