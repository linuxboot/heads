"""Trial controller tests with inert files and mocked host/maintenance commands."""
import contextlib
import errno
import hashlib
import importlib.util
import io
import json
import os
import signal
import shlex
import shutil
import stat
import sys
import time
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

if __package__:
    from .fork_fixture import SubreaperTestCase, fixture_inode_flags, watch_process
else:
    from fork_fixture import SubreaperTestCase, fixture_inode_flags, watch_process

BASE = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('integration_under_test', BASE / 'integrate.py')
M = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(M)
NAMES = ('payload-builder.py', 'candidate-verify.py', 'header-verify.sh', 'stage-exitrd.sh', 'module-setup.sh')


def stop_owned_session(process):
    try:
        os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    except ChildProcessError:
        process.poll()  # Synchronize Popen after a separate waitpid reaped it.
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    process.wait(timeout=5)


def fixture_image_hash(digest=None):
    def checked(path, kernel):
        value = hashlib.sha256(path.read_bytes()).hexdigest() if digest is None else digest
        return contextlib.nullcontext(value)
    return mock.patch.object(M, 'checked_image_hash', side_effect=checked)


class IntegrationFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='exitrd-integration-inert-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ram = self.root / 'ram'
        self.ram.mkdir()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(fixture_inode_flags(self.root))
        for name, value in {'LIB': self.root / 'lib', 'MOD': self.root / 'module',
                            'AUTO': self.root / 'autoconf', 'RAM': self.ram,
                            'FILES': {n: '# inert ' + n + '\n' for n in NAMES}}.items():
            self.stack.enter_context(mock.patch.object(M, name, value))
        # The test directories belong to the unprivileged test user; production
        # root/path permission guards are not disabled in the delivery.
        self.stack.enter_context(mock.patch.object(M, 'trusted_parents'))
        self.stack.enter_context(mock.patch.object(M, 'trusted_bytes', side_effect=lambda p, **kw: p.read_bytes()))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        self.stack.enter_context(mock.patch.object(M, 'READY_PATH', self.root / 'retained-ready'))


    def wait_for_child_ready(self, process, marker, timeout=5):
        deadline = time.monotonic() + timeout
        while not marker.exists():
            self.assertIsNone(os.waitid(os.P_PID, process.pid,
                                        os.WEXITED | os.WNOWAIT | os.WNOHANG),
                              'inert process exited before reporting readiness')
            if time.monotonic() >= deadline:
                self.fail('inert child readiness timed out before cancellation was tested')
            time.sleep(.01)
        # Children publish the complete PID with rename, never a partial write.
        return int(marker.read_text())


class IntegrationTests(IntegrationFixture):
    def test_install_is_opt_in_and_does_not_create_autoconfig(self):
        M.install()
        for path, content in M.targets().items():
            self.assertEqual(path.read_bytes(), content)
        self.assertFalse(M.AUTO.exists())
        self.assertFalse(list(self.ram.iterdir()))
        self.assertEqual(list(M.targets())[-1], M.MOD / 'module-setup.sh')

    def test_exact_install_can_be_repeated_without_overwriting(self):
        M.install()
        inodes = {p: p.stat().st_ino for p in M.targets()}
        with mock.patch.object(M, 'atomic_new', side_effect=AssertionError('unexpected rewrite')):
            M.install()
        self.assertEqual(inodes, {p: p.stat().st_ino for p in M.targets()})

    def test_partial_install_can_resume_then_remove_exact_files(self):
        real = M.atomic_new
        calls = 0
        def interrupted(path, data, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 3:
                raise OSError('inert interruption')
            real(path, data, **kwargs)
        with mock.patch.object(M, 'atomic_new', side_effect=interrupted):
            with self.assertRaises(OSError):
                M.install()
        self.assertFalse((M.MOD / 'module-setup.sh').exists())
        M.install()
        M.uninstall_staged()
        self.assertFalse(M.LIB.exists())
        self.assertFalse(M.MOD.exists())

    def test_existing_unrelated_file_prevents_all_writes(self):
        M.MOD.mkdir()
        (M.MOD / 'foreign').write_text('keep')
        with self.assertRaises(M.IntegrationError):
            M.install()
        self.assertFalse(M.LIB.exists())
        self.assertEqual((M.MOD / 'foreign').read_text(), 'keep')

    def test_uninstall_syncs_module_before_deleting_library_and_parents_before_success(self):
        module_parent = self.root / 'modules.d'
        lib_parent = self.root / 'local-lib'
        module_parent.mkdir()
        lib_parent.mkdir()
        with mock.patch.object(M, 'MOD', module_parent / 'mod'), mock.patch.object(M, 'LIB', lib_parent / 'lib'):
            M.install()
            sync = M.fsync_dir
            expected_lib = {p: p.read_bytes() for p in M.targets() if p.parent == M.LIB}
            def fail_module_sync(directory):
                if directory == module_parent:
                    self.assertFalse(M.MOD.exists())
                    self.assertEqual({p: p.read_bytes() for p in expected_lib}, expected_lib)
                    raise OSError('inert module parent sync failure')
                sync(directory)
            with mock.patch.object(M, 'fsync_dir', side_effect=fail_module_sync), \
                    contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaisesRegex(OSError, 'module parent'):
                M.uninstall_staged()
            self.assertNotIn('TRIAL_COMPONENTS_REMOVED', out.getvalue())
            def fail_lib_sync(directory):
                if directory == lib_parent:
                    self.assertFalse(M.LIB.exists())
                    raise OSError('inert lib parent sync failure')
                sync(directory)
            with mock.patch.object(M, 'fsync_dir', side_effect=fail_lib_sync), \
                    contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaisesRegex(OSError, 'lib parent'):
                M.uninstall_staged()
            self.assertNotIn('TRIAL_COMPONENTS_REMOVED', out.getvalue())
            with mock.patch.object(M, 'fsync_dir', wraps=sync) as synced, \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                M.uninstall_staged()
            self.assertEqual(synced.call_args_list, [mock.call(module_parent), mock.call(lib_parent)])
            self.assertIn('TRIAL_COMPONENTS_REMOVED', out.getvalue())

    def test_uninstall_checks_both_component_mounts_before_removing_any_file(self):
        M.install()
        original = {p: p.read_bytes() for p in M.targets()}
        statvfs = os.statvfs
        for directory in (M.LIB, M.MOD):
            def read_flags(path):
                return mock.Mock(f_flag=os.ST_RDONLY) if path == directory else statvfs(path)

            with self.subTest(directory=directory), mock.patch.object(os, 'statvfs', side_effect=read_flags):
                with self.assertRaisesRegex(M.IntegrationError, 'read-only') as raised:
                    M.uninstall_staged()
                self.assertIn(str(directory), str(raised.exception))
                self.assertEqual({p: p.read_bytes() for p in original}, original)
        M.uninstall_staged()
        self.assertFalse(any(p.exists() for p in original))

    def test_uninstall_checks_inode_flags_before_removing_any_file(self):
        # Distinguish the parent of LIB from the parent of MOD for rmdir.
        for name in ('LIB', 'MOD'):
            parent = self.root / (name + '-parent')
            parent.mkdir()
            self.stack.enter_context(mock.patch.object(M, name, parent / 'components'))
        for protected, flags in ((M.LIB / 'payload-builder.py', 0x10),
                                 (M.MOD / 'stage-exitrd.sh', 0x20),
                                 (M.LIB, 0x10), (M.MOD, 0x20),
                                 (M.LIB.parent, 0x20), (M.MOD.parent, 0x10),
                                 (M.LIB, OSError(errno.ENOTTY, 'Unsupported ioctl'))):
            with self.subTest(path=protected, flags=flags):
                M.install()
                before = {p: (p.stat().st_ino, p.read_bytes()) for p in M.targets()}

                with fixture_inode_flags(self.root, protected, flags):
                    with self.assertRaises(M.IntegrationError) as raised:
                        M.uninstall_staged()
                if isinstance(flags, OSError):
                    self.assertIs(raised.exception.__cause__, flags)
                    self.assertIn(f'for {protected}:', str(raised.exception))
                else:
                    self.assertTrue(str(raised.exception).endswith(f' on {protected}.'), raised.exception)
                self.assertEqual({p: (p.stat().st_ino, p.read_bytes()) for p in before}, before)
        M.uninstall_staged()
        self.assertFalse(M.LIB.exists() or M.MOD.exists())

    def test_uninstall_uses_fixture_readiness_and_preserves_active_components(self):
        M.install()
        M.READY_PATH.touch()
        with self.assertRaisesRegex(M.IntegrationError, 'active in RAM'):
            M.uninstall_staged()
        self.assertTrue(all(p.exists() for p in M.targets()))
        M.READY_PATH.unlink()
        real_exists = Path.exists
        def exists(path):
            if path == Path('/run/initramfs/etc/v56-exitrd/READY'):
                return True
            return real_exists(path)
        with mock.patch.object(Path, 'exists', exists):
            M.uninstall_staged()
        self.assertFalse(M.LIB.exists())
        self.assertFalse(M.MOD.exists())

    def test_modified_component_is_never_overwritten_or_removed(self):
        M.install()
        path = M.LIB / 'payload-builder.py'
        path.write_text('different')
        for action in (M.install, M.uninstall_staged):
            with self.assertRaises(M.IntegrationError):
                action()
            self.assertTrue(all(p.exists() for p in M.targets()))
            self.assertEqual(path.read_text(), 'different')

    def test_enabled_auto_config_prevents_trial_mutations(self):
        M.AUTO.write_text('enabled')
        for action in (M.install, M.uninstall_staged):
            with self.assertRaises(M.IntegrationError):
                action()
        self.assertFalse(M.LIB.exists())

    def test_atomic_publication_does_not_overwrite_existing_path(self):
        dest = self.root / 'existing'
        dest.write_text('original')
        with self.assertRaises(FileExistsError):
            M.atomic_new(dest, b'new')
        self.assertEqual(dest.read_text(), 'original')
        self.assertFalse(list(self.root.glob('.v56-exitrd-*')))

    def test_prior_candidate_or_activation_receipt_prevents_build(self):
        M.install()
        for name in ('prova-test.img', 'verified-test.sha256'):
            existing = self.ram / name
            existing.write_text('preserve')
            with mock.patch.object(M, 'maintenance_guard'), mock.patch.object(M, 'guarded') as build:
                with self.assertRaises(M.IntegrationError):
                    M.candidate('test')
                build.assert_not_called()
            self.assertEqual(existing.read_text(), 'preserve')
            existing.unlink()

    def test_trial_checks_scratch_before_first_allocation(self):
        M.install()
        tmp = self.ram / 'tmp'
        tmp.mkdir(mode=0o700)
        # Host checks pass as for a recognized older common.sh. Model the
        # root-owned scratch inode and two mounts of the same filesystem.
        real_lstat = Path.lstat
        actual = tmp.lstat()
        def info(path):
            if path != tmp:
                return real_lstat(path)
            return stat_result
        class ScratchReached(Exception):
            pass
        for mode, owner, mount, accepted in (
                (stat.S_IFDIR | 0o700, 0, 1, True),
                (stat.S_IFDIR | 0o700, 0, 2, False),
                (stat.S_IFDIR | 0o755, 0, 1, False),
                (stat.S_IFDIR | 0o700, 1, 1, False),
                (stat.S_IFLNK | 0o777, 0, 1, False)):
            stat_result = mock.Mock(spec=actual, st_mode=mode, st_uid=owner)
            with self.subTest(mode=mode, owner=owner, mount=mount), \
                    mock.patch.object(M, 'GUARD', ':'), mock.patch.object(Path, 'lstat', info), \
                    mock.patch.object(M, 'mount_identity', side_effect=lambda p, **kw: (99, mount if p == tmp else 1)), \
                    mock.patch.object(M.tempfile, 'mkdtemp', side_effect=ScratchReached) as allocate:
                with self.assertRaises(ScratchReached if accepted else M.IntegrationError):
                    M.candidate('test')
                self.assertEqual(allocate.call_count, int(accepted))

    def test_trial_build_inherits_only_the_owned_maintenance_lock(self):
        M.install()
        (self.ram / 'tmp').mkdir()
        locks = (self.root / "maintenance's lock", self.root / 'integration.lock')
        locks[0].touch(mode=0o600)
        inode = locks[0].stat().st_ino
        header = self.ram / 'header.img'
        header.write_bytes(b'INERT TRIAL HEADER')
        common = self.root / 'module-common.sh'
        common.write_text((BASE / 'datashur/common.sh').read_text().replace(
            '/run/datashur-maint.lock', shlex.quote(str(locks[0]))) + '\nDS_RAM=' + shlex.quote(str(self.ram)) +
            '\nds_build_guard() { return 0; }\nds_image_crypttab() { printf "inert crypttab\\n"; }\n')
        module = self.root / 'module-setup.sh'
        module.write_text((BASE / 'datashur/module-setup.sh').read_text()
                          .replace('. /usr/local/lib/datashur-maint/common.sh',
                                   '. ' + shlex.quote(str(common))))
        probe = self.root / 'lock-probe.py'
        probe.write_text('import json,os,sys\n'
                         'owned=set()\n'
                         'for name in os.listdir("/proc/self/fd"):\n'
                         ' try:\n'
                         '  info=os.fstat(int(name)); owned.add((info.st_dev,info.st_ino))\n'
                         ' except OSError: pass\n'
                         'result={"declared":os.environ.get("DS_LOCK_FD")}\n'
                         'for name,path in zip(("maintenance","integration"),sys.argv[1:]):\n'
                         ' info=os.stat(path); result[name]=(info.st_dev,info.st_ino) in owned\n'
                         'print(json.dumps(result))\n')
        probe_argv = [sys.executable, str(probe), *(str(path) for path in locks)]
        build = ('set -euo pipefail\ninitdir=' + shlex.quote(str(self.ram / 'module-build')) + '\n'
                 'DRACUT_TMPDIR="$2"\noutfile="$2/prova-$1.img"\n'
                 'inst_dir() { mkdir -p "$initdir$1"; }\n'
                 '. ' + shlex.quote(str(module)) + '\ninstall\nprintf candidate > "$outfile"\n' + shlex.join(probe_argv))
        query_reports = []
        def host_check(**kwargs):
            self.assertEqual(stat.S_IMODE(locks[0].stat().st_mode), 0o600)
            self.assertEqual(locks[0].stat().st_ino, inode)
            query_reports.append(json.loads(M.query(probe_argv)))
        real_fstat = os.fstat
        def root_owned_fixture(fd):
            # Only normalize ownership of these unprivileged fixture files;
            # file identity, mode, links, actual descriptors and flock stay real.
            values = list(real_fstat(fd))
            values[4] = 0
            return os.stat_result(values)
        signals = (signal.SIGHUP, signal.SIGTERM, signal.SIGCHLD)
        previous = {sig: signal.getsignal(sig) for sig in signals}
        try:
            with mock.patch.object(M, 'LOCK_PATHS', locks), \
                    mock.patch.object(M, 'SAFE_ENV', dict(M.SAFE_ENV, HOME=str(self.root))), \
                    mock.patch.object(M.os, 'fstat', side_effect=root_owned_fixture), \
                    mock.patch.object(M.os, 'umask'), mock.patch.object(M.resource, 'setrlimit'), \
                    mock.patch.object(M.sys, 'dont_write_bytecode', sys.dont_write_bytecode), \
                    mock.patch.object(M.sys, 'argv', ['exitrd-r6.py', 'candidate', 'test']), \
                    mock.patch.object(M, 'host_check', side_effect=host_check), \
                    mock.patch.object(M, 'maintenance_guard'), mock.patch.object(M, 'verify'), \
                    mock.patch.object(M, 'BUILD', build):
                self.assertEqual(M.main(), 0, 'trial build could not reuse its held lock')
        finally:
            for sig, handler in previous.items():
                signal.signal(sig, handler)
        self.assertEqual(query_reports, [{'declared': None, 'maintenance': False, 'integration': False}])
        logs = list(self.ram.glob('exitrd-build-test-*.log'))
        self.assertEqual(len(logs), 1)
        inherited = json.loads(logs[0].read_text())
        self.assertTrue(inherited['maintenance'])
        self.assertFalse(inherited['integration'])
        self.assertTrue(inherited['declared'].isdigit())
        self.assertEqual((self.ram / 'module-build/luks/header.img').read_bytes(), header.read_bytes())
        for lock in locks:
            result = subprocess.run(['flock', '-n', str(lock), 'true'], capture_output=True, timeout=5)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_failed_build_retry_keeps_distinct_logs(self):
        M.install()
        (self.ram / 'tmp').mkdir()
        legacy = self.ram / 'exitrd-build-test.log'
        legacy.write_bytes(b'earlier diagnostics')
        with mock.patch.object(M, 'maintenance_guard'), \
                mock.patch.object(M, 'SAFE_ENV', dict(M.SAFE_ENV, HOME=str(self.root))), \
                mock.patch.object(M, 'BUILD', 'printf "inert failure\\n"; exit 7'):
            for attempt in range(2):
                with self.subTest(attempt=attempt):
                    with self.assertRaises((M.IntegrationError, OSError)) as raised:
                        M.candidate('test')
                    self.assertIsInstance(raised.exception, M.IntegrationError)
        logs = sorted(self.ram.glob('exitrd-build-test*.log'))
        self.assertEqual(len(logs), 3)
        self.assertEqual(legacy.read_bytes(), b'earlier diagnostics')
        self.assertEqual([p.read_bytes() for p in logs if p != legacy], [b'inert failure\n'] * 2)

    def test_cancelled_trial_reclaims_only_its_scratch_tree(self):
        M.install()
        scratch_parent = self.ram / 'tmp'
        scratch_parent.mkdir()
        neighbor = scratch_parent / 'earlier-owner'
        neighbor.mkdir()
        (neighbor / 'keep').write_bytes(b'preserve')
        marker = self.ram / 'scratch-ready'
        image = self.ram / 'prova-test.img'
        build = ('set -euo pipefail\n'
                 'scratch=${2:-' + shlex.quote(str(scratch_parent)) + '}\n'
                 'mkdir -p "$scratch/dracut.stub"\n'
                 'printf partial > "$scratch/dracut.stub/header-copy"\n'
                 'printf candidate > ' + shlex.quote(str(image)) + '\n'
                 'printf "build diagnostics\\n"\n'
                 'printf "%s" "$scratch" > ' + shlex.quote(str(marker)) + '\n'
                 'exec sleep 20\n')
        real_wait = M.wait_for_exit
        def cancel_when_ready(proc, timeout, check_signals=None):
            deadline = time.monotonic() + 5
            while not marker.exists():
                if time.monotonic() >= deadline:
                    self.fail('build did not populate its scratch tree')
                time.sleep(.005)
            return real_wait(proc, .1, check_signals=check_signals)
        with mock.patch.object(M, 'maintenance_guard'), mock.patch.object(M, 'BUILD', build), \
                mock.patch.object(M, 'SAFE_ENV', dict(M.SAFE_ENV, HOME=str(self.root))), \
                mock.patch.object(M, 'wait_for_exit', side_effect=cancel_when_ready):
            with self.assertRaises(subprocess.TimeoutExpired):
                M.candidate('test')
        self.assertEqual(set(scratch_parent.iterdir()), {neighbor})
        self.assertFalse(list(scratch_parent.glob('exitrd-scratch-*')))
        self.assertEqual((neighbor / 'keep').read_bytes(), b'preserve')
        self.assertEqual(image.read_bytes(), b'candidate')
        logs = list(self.ram.glob('exitrd-build-test-*.log'))
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0].read_bytes(), b'build diagnostics\n')

    def test_retained_module_diagnostics_are_bounded_and_do_not_follow_links(self):
        scratch = self.ram / 'scratch'
        work = scratch / 'v56-exitrd.valid'
        (work / 'builder').mkdir(parents=True)
        (work / 'metadata.json').write_bytes(b'M' * (64 * 1024 + 1))
        (work / 'builder/dracut.log').write_bytes(b'L' * (4 * 1024 * 1024 + 1))
        outside = self.root / 'outside'
        outside.mkdir()
        (outside / 'metadata.json').write_bytes(b'OUTSIDE_METADATA')
        (outside / 'dracut.log').write_bytes(b'OUTSIDE_LOG')
        (scratch / 'v56-exitrd.linked-work').symlink_to(outside, target_is_directory=True)
        linked = scratch / 'v56-exitrd.linked-files'
        linked.mkdir()
        (linked / 'metadata.json').symlink_to(outside / 'metadata.json')
        (linked / 'builder').symlink_to(outside, target_is_directory=True)
        pipe = scratch / 'v56-exitrd.pipe'
        pipe.mkdir()
        os.mkfifo(pipe / 'metadata.json')
        log = self.ram / 'private.log'
        log.write_bytes(b'original log\n')
        # A blocking open of the writerless FIFO must fail the test within a
        # deadline, without leaving the unittest process stuck in open().
        script = ("from pathlib import Path; import runpy, sys; "
                  "retain = runpy.run_path(sys.argv[1])['retain_build_diagnostics']; "
                  "retain(Path(sys.argv[2]), Path(sys.argv[3]))")
        subprocess.run([sys.executable, '-I', '-B', '-c', script,
                        str(BASE / 'integrate.py'), str(scratch), str(log)],
                       check=True, timeout=5)
        result = log.read_bytes()
        self.assertTrue(result.startswith(b'original log\n'))
        self.assertEqual(result.count(b'M'), 64 * 1024)
        self.assertEqual(result.count(b'L'), 4 * 1024 * 1024)
        self.assertEqual(result.count(b'[truncated]'), 2)
        self.assertNotIn(b'OUTSIDE_', result)
        self.assertLess(len(result), 64 * 1024 + 4 * 1024 * 1024 + 1024)

    def test_trial_build_failure_retry_and_no_replace_on_current_and_legacy_guards(self):
        M.install()
        (self.ram / 'tmp').mkdir()
        common = self.root / 'build-common.sh'
        verify_script = self.root / 'header-verify.sh'
        verify_script.write_text('verify_image() { [[ $(cat "${2:-$DS_RAM/prova-$1.img}") == COMPLETE ]]; }\n')
        public = self.ram / 'prova-test.img'
        copying = self.ram / 'copy-in-progress'
        real_wait = M.wait_for_exit
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                common.write_text('DS_RAM=' + shlex.quote(str(self.ram)) + '\n' +
                                  '\n'.join(name + '() { :; }' for name in
                                            ('ds_host', 'ds_boot', 'ds_swap', 'ds_ram', 'ds_crypttab',
                                             'ds_kernel', 'ds_fresh_header')) + '\n' +
                                  ('' if legacy else 'ds_trial_output() { :; }\n'))
                for scenario in ('partial', 'cancelled', 'invalid', 'foreign', 'complete'):
                    with self.subTest(scenario=scenario):
                        dracut = ('dracut() {\n  local out="${@: -2:1}"\n'
                                  '  printf PARTIAL > "$out"\n')
                        if scenario == 'partial':
                            dracut += '  return 7\n'
                        elif scenario == 'cancelled':
                            dracut += '  : > ' + shlex.quote(str(copying)) + '\n  exec sleep 20\n'
                        elif scenario == 'foreign':
                            # An independent entry occupies the public name before publication.
                            dracut += '  rm -f -- "$DS_RAM/prova-test.img"\n  printf FOREIGN > "$DS_RAM/prova-test.img"\n'
                            if not legacy:
                                dracut += '  printf COMPLETE > "$out"\n'
                        elif scenario == 'complete':
                            dracut += ('  [[ " $* " == *" --no-uefi "* ]] || return 42\n'
                                       '  printf COMPLETE > "$TMPDIR/source.img"\n'
                                       '  cp --reflink=auto "$TMPDIR/source.img" "$out"\n')
                        build = dracut + '}\n' + M.BUILD.replace(
                            '/usr/local/lib/datashur-maint/common.sh', shlex.quote(str(common))).replace(
                            '/usr/local/lib/v56-exitrd/header-verify.sh', shlex.quote(str(verify_script)))
                        def wait_for_copy(proc, timeout, check_signals=None):
                            if scenario == 'cancelled':
                                deadline = time.monotonic() + 5
                                while not copying.exists():
                                    if time.monotonic() >= deadline:
                                        self.fail('trial did not reach the final copy')
                                    time.sleep(.005)
                                timeout = .05
                            return real_wait(proc, timeout, check_signals=check_signals)

                        with mock.patch.object(M, 'maintenance_guard'), mock.patch.object(M, 'BUILD', build), \
                                mock.patch.object(M, 'wait_for_exit', side_effect=wait_for_copy), \
                                mock.patch.object(M, 'verify') as verify:
                            if scenario == 'complete':
                                M.candidate('test')
                                verify.assert_called_once()
                                self.assertEqual(public.read_bytes(), b'COMPLETE')
                            else:
                                expected = subprocess.TimeoutExpired if scenario == 'cancelled' else (M.IntegrationError, OSError)
                                with self.assertRaises(expected):
                                    M.candidate('test')
                                verify.assert_not_called()
                                if scenario == 'foreign':
                                    self.assertEqual(public.read_bytes(), b'FOREIGN')
                                else:
                                    self.assertFalse(public.exists())
                            copying.unlink(missing_ok=True)
                            public.unlink(missing_ok=True)
                            self.assertEqual(list((self.ram / 'tmp').iterdir()), [])

    def test_retained_diagnostics_warn_on_read_error_but_skip_missing_files(self):
        scratch = self.ram / 'scratch'
        work = scratch / 'v56-exitrd.failed'
        (work / 'builder').mkdir(parents=True)
        (scratch / 'v56-exitrd.empty').mkdir()
        (work / 'metadata.json').write_bytes(b'retained metadata')
        nested_log = work / 'builder/dracut.log'
        nested_log.touch()
        log = self.ram / 'build.log'
        log.touch()
        stderr = io.StringIO()
        fdopen = os.fdopen

        @contextlib.contextmanager
        def unreadable_log(fd, mode):
            with fdopen(fd, mode) as stream:
                if mode == 'rb' and os.path.samestat(os.fstat(fd), nested_log.stat()):
                    yield mock.Mock(read=mock.Mock(side_effect=OSError(5, 'inert I/O error')))
                else:
                    yield stream

        with mock.patch.object(os, 'fdopen', unreadable_log), contextlib.redirect_stderr(stderr):
            M.retain_build_diagnostics(scratch, log)
        self.assertIn('retained metadata', log.read_text())
        self.assertIn('builder/dracut.log', stderr.getvalue())
        self.assertIn('inert I/O error', stderr.getvalue())
        self.assertNotIn('v56-exitrd.empty', stderr.getvalue())

    def test_diagnostic_copy_failure_warns_and_preserves_build_outcome(self):
        M.install()
        (self.ram / 'tmp').mkdir()
        for build_error in (None, M.IntegrationError('original build failure')):
            def build(argv, log, **kwargs):
                if build_error:
                    raise build_error
                (Path(argv[-1]) / 'prova-test.img').write_bytes(b'COMPLETE')
            stderr = io.StringIO()
            with self.subTest(build_error=build_error), mock.patch.object(M, 'maintenance_guard'), \
                    mock.patch.object(M, 'guarded', side_effect=build), \
                    mock.patch.object(M, 'retain_build_diagnostics', side_effect=OSError('diagnostic failure')), \
                    mock.patch.object(M, 'verify') as verify, contextlib.redirect_stderr(stderr):
                if build_error:
                    with self.assertRaises(M.IntegrationError) as raised:
                        M.candidate('test')
                    self.assertIs(raised.exception, build_error)
                    verify.assert_not_called()
                else:
                    M.candidate('test')
                    verify.assert_called_once()
                    (self.ram / 'prova-test.img').unlink()
                self.assertIn('diagnostic failure', stderr.getvalue())
                self.assertEqual(list((self.ram / 'tmp').iterdir()), [])

    def run_candidate_cleanup_signal(self, outcome, signum):
        M.install()
        ram = self.root / f'cleanup-{outcome}-{signum}'
        previous = ram / 'tmp/previous-work'
        previous.mkdir(parents=True)
        (previous / 'keep').write_bytes(b'prior work')
        image = ram / 'prova-test.img'
        marker = ram / 'builder-ready'
        build = ('set -euo pipefail\n'
                 'mkdir -p "$2/dracut.stub" "$2/v56-exitrd.inert/builder/tmp"\n'
                 'printf partial > "$2/dracut.stub/header-copy"\n'
                 'printf bulk > "$2/v56-exitrd.inert/builder/tmp/archive"\n'
                 'printf metadata > "$2/v56-exitrd.inert/metadata.json"\n'
                 'printf diagnostic > "$2/v56-exitrd.inert/builder/dracut.log"\n'
                 'printf candidate > "$2/prova-$1.img"\n'
                 'printf "build log\\n"\n'
                 ': > ' + shlex.quote(str(marker)) + '\n' +
                 ('exec sleep 20\n' if outcome == 'cancelled' else
                  'exit 7\n' if outcome == 'failed' else 'exit 0\n'))
        owners, processes, build_errors, removed = [], [], [], []
        real_temp = tempfile.mkdtemp
        real_rmtree = shutil.rmtree
        real_spawn = M.subprocess.Popen
        real_guarded = M.guarded
        real_wait = M.wait_for_exit
        def own_scratch(*args, **kwargs):
            owner = real_temp(*args, **kwargs)
            owners.append(Path(owner))
            return owner
        def spawn(*args, **kwargs):
            process = real_spawn(*args, **kwargs)
            processes.append(process)
            return process
        def guarded(*args, **kwargs):
            try:
                return real_guarded(*args, **kwargs)
            except BaseException as error:
                build_errors.append(error)
                raise
        def wait(process, timeout, check_signals=None):
            if outcome == 'cancelled':
                deadline = time.monotonic() + 5
                while not marker.exists():
                    self.assertIsNone(os.waitid(os.P_PID, process.pid,
                                                os.WEXITED | os.WNOWAIT | os.WNOHANG))
                    if time.monotonic() >= deadline:
                        self.fail('builder did not reach cancellation point')
                    time.sleep(.005)
                os.kill(os.getpid(), signal.SIGINT)
            return real_wait(process, timeout, check_signals=check_signals)
        def delete(name, **kwargs):
            # A raised signal here would abandon an explicitly owned tree.
            self.assertEqual(name, owners[0])
            self.assertIsNotNone(processes[0].returncode)
            self.assertTrue((Path(name) / 'dracut.stub/header-copy').exists())
            os.kill(os.getpid(), signum)
            result = real_rmtree(name, **kwargs)
            removed.append(name)
            return result
        old_handlers = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
        stderr = io.StringIO()
        def interrupt(sig, frame):
            raise KeyboardInterrupt(f'handled signal {sig}')
        try:
            for sig in old_handlers:
                signal.signal(sig, interrupt)
            with mock.patch.object(M, 'RAM', ram), mock.patch.object(M, 'maintenance_guard'), \
                    mock.patch.object(M, 'BUILD', build), \
                    mock.patch.object(M, 'SAFE_ENV', dict(M.SAFE_ENV, HOME=str(self.root))), \
                    mock.patch.object(M.subprocess, 'Popen', side_effect=spawn), \
                    mock.patch.object(M, 'guarded', side_effect=guarded), \
                    mock.patch.object(M, 'wait_for_exit', side_effect=wait), \
                    mock.patch.object(M.tempfile, 'mkdtemp', side_effect=own_scratch), \
                    mock.patch.object(M.shutil, 'rmtree', side_effect=delete), \
                    mock.patch.object(M, 'verify') as verify, contextlib.redirect_stderr(stderr):
                expected = M.IntegrationError if outcome == 'failed' else KeyboardInterrupt
                with self.assertRaises(BaseException) as raised:
                    M.candidate('test')
                self.assertIsInstance(raised.exception, expected)
                if outcome != 'success':
                    self.assertIs(raised.exception, build_errors[0])
                verify.assert_not_called()
        finally:
            for sig, handler in old_handlers.items():
                signal.signal(sig, handler)
        self.assertEqual(removed, [owners[0]])
        self.assertEqual(set((ram / 'tmp').iterdir()), {previous})
        self.assertEqual((previous / 'keep').read_bytes(), b'prior work')
        if outcome == 'success':
            self.assertEqual(image.read_bytes(), b'candidate')
        else:
            self.assertFalse(image.exists())
        self.assertEqual('Resume verification' in stderr.getvalue(), outcome == 'success')
        logs = list(ram.glob('exitrd-build-test-*.log'))
        self.assertEqual(len(logs), 1)
        for expected in (b'build log', b'metadata', b'diagnostic'):
            self.assertIn(expected, logs[0].read_bytes())

    def test_candidate_cleanup_delivers_pending_signal_after_success(self):
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signum=signum):
                self.run_candidate_cleanup_signal('success', signum)

    def test_candidate_cleanup_signal_preserves_build_error(self):
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signum=signum):
                self.run_candidate_cleanup_signal('failed', signum)

    def test_candidate_cleanup_second_signal_preserves_first_cancellation(self):
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signum=signum):
                self.run_candidate_cleanup_signal('cancelled', signum)

    def test_second_signal_at_legacy_cleanup_handoff_preserves_ownership_and_error(self):
        M.install()
        real_wait = M.wait_for_exit
        original = KeyboardInterrupt('first interruption')
        later = KeyboardInterrupt('second interruption')
        def interrupt(signum, frame):
            raise original if signum == signal.SIGINT else later

        def cancel_after_claim(process, timeout, check_signals):
            deadline = time.monotonic() + 5
            while not ready.exists():
                if time.monotonic() >= deadline:
                    self.fail('builder did not claim the legacy output')
                time.sleep(.005)
            os.kill(os.getpid(), signal.SIGINT)
            return real_wait(process, timeout, check_signals)

        for signum in (signal.SIGINT, signal.SIGTERM):
            previous = signal.signal(signum, interrupt)
            self.addCleanup(signal.signal, signum, previous)
        for stopped in (True, False):
            with self.subTest(stopped=stopped), contextlib.ExitStack() as stack:
                ram = self.ram / ('stopped' if stopped else 'unconfirmed')
                ram.mkdir()
                stack.enter_context(mock.patch.object(M, 'RAM', ram))
                parent = ram / 'tmp'
                parent.mkdir()
                image, receipt = M.kernel_paths('test')
                ready = ram / 'builder-ready'
                build = ('set -eu\n'
                         'printf partial > "$2/legacy-output"\n'
                         'ln "$2/legacy-output" ' + shlex.quote(str(image)) + '\n'
                         'printf diagnostic\n'
                         ': > ' + shlex.quote(str(ready)) + '\nexec sleep 20')
                stack.enter_context(mock.patch.object(M, 'maintenance_guard'))
                stack.enter_context(mock.patch.object(M, 'BUILD', build))
                stack.enter_context(mock.patch.object(M, 'wait_for_exit', side_effect=cancel_after_claim))
                if not stopped:
                    # Still reap the real leader; model an unconfirmed group.
                    real_stop = M.wait_for_build_group
                    def unconfirmed(proc):
                        self.assertTrue(real_stop(proc))
                        return False
                    stack.enter_context(mock.patch.object(M, 'wait_for_build_group', side_effect=unconfirmed))
                verify = stack.enter_context(mock.patch.object(M, 'verify'))
                sent = []
                def interrupt_handoff(frame, event, arg):
                    if (frame.f_code is M.build_trial_image.__code__ and event == 'line' and not sent
                            and isinstance(sys.exc_info()[1], (KeyboardInterrupt, M.BuildNotStopped))):
                        sent.append(sys.exc_info()[1])
                        os.kill(os.getpid(), signal.SIGTERM)
                    return interrupt_handoff
                previous_trace = sys.gettrace()
                try:
                    sys.settrace(interrupt_handoff)
                    with self.assertRaises((KeyboardInterrupt, M.BuildNotStopped)) as raised:
                        M.candidate('test')
                finally:
                    sys.settrace(previous_trace)
                self.assertEqual(len(sent), 1)
                verify.assert_not_called()
                self.assertFalse(receipt.exists())
                if stopped:
                    self.assertFalse(image.exists(), 'incomplete legacy image survived cancellation')
                    self.assertEqual(list(parent.iterdir()), [])
                    self.assertIs(raised.exception, original)
                else:
                    scratch, = parent.iterdir()
                    self.assertTrue(image.samefile(scratch / 'legacy-output'))
                    self.assertIsInstance(raised.exception, M.BuildNotStopped)
                    self.assertIn(str(scratch), str(raised.exception))

    def test_interrupted_publication_reports_verify_only_for_its_surviving_image(self):
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous)
        M.install()
        (self.ram / 'tmp').mkdir()
        image, receipt = M.kernel_paths('test')
        tool = self.root / "trial scripts/owner's renamed tool.py"
        for legacy in (False, True):
            build = ('printf complete > "$2/legacy-output"; ln "$2/legacy-output" ' + shlex.quote(str(image))
                     if legacy else 'printf complete > "$2/prova-$1.img"')
            for state in ('owned', 'replaced', 'discarded', 'early'):
                def stop_during_cleanup(scratch, log):
                    if state == 'replaced':
                        other = self.ram / 'other'
                        other.write_bytes(b'other')
                        other.replace(image)
                    elif state == 'discarded':
                        image.unlink()
                    if state != 'early':
                        os.kill(os.getpid(), signal.SIGINT)

                stderr = io.StringIO()
                with self.subTest(legacy=legacy, state=state), contextlib.redirect_stderr(stderr), \
                        mock.patch.object(M.sys, 'argv', [str(tool), 'candidate', 'test']), \
                        mock.patch.object(M, 'maintenance_guard'), mock.patch.object(M, 'BUILD', build), \
                        mock.patch.object(M, 'retain_build_diagnostics', side_effect=stop_during_cleanup), \
                        mock.patch.object(M, 'verify') as verify, contextlib.ExitStack() as overrides:
                    if state == 'early':
                        overrides.enter_context(mock.patch.object(M, 'guarded', side_effect=KeyboardInterrupt))
                    with self.assertRaises(KeyboardInterrupt):
                        M.candidate('test')
                    verify.assert_not_called()
                    if state == 'owned':
                        command = next((line for line in stderr.getvalue().splitlines() if line.startswith('sudo ')), '')
                        self.assertEqual(shlex.split(command), ['sudo', 'python3', '-I', str(tool), 'verify', 'test'])
                        self.assertEqual(image.read_bytes(), b'complete')
                    else:
                        self.assertNotIn('sudo ', stderr.getvalue())
                        if state == 'replaced':
                            self.assertEqual(image.read_bytes(), b'other')
                        else:
                            self.assertFalse(image.exists())
                    self.assertFalse(receipt.exists())
                image.unlink(missing_ok=True)

    def test_scratch_cleanup_error_can_resume_only_a_published_candidate(self):
        M.install()
        (self.ram / 'tmp').mkdir()
        image, receipt = M.kernel_paths('test')
        tool = self.root / "trial scripts/owner's renamed tool.py"
        real_cleanup = shutil.rmtree
        for legacy in (False, True):
            build = ('printf complete > "$2/legacy-output"; ln "$2/legacy-output" ' + shlex.quote(str(image))
                     if legacy else 'printf complete > "$2/prova-$1.img"')
            for state in ('owned', 'replaced', 'early', 'inaccessible'):
                cleanup_error = OSError('inert scratch failure')
                build_error = OSError('inert build failure')
                def stop_cleanup(scratch):
                    self.addCleanup(real_cleanup, scratch)
                    if state == 'replaced':
                        other = self.ram / 'other'
                        other.write_bytes(b'other')
                        other.replace(image)
                    if state == 'inaccessible':
                        overrides.enter_context(mock.patch.object(M, 'still_owns_image', side_effect=PermissionError))
                    raise cleanup_error

                stderr = io.StringIO()
                with self.subTest(legacy=legacy, state=state), contextlib.redirect_stderr(stderr), \
                        mock.patch.object(M.sys, 'argv', [str(tool), 'candidate', 'test']), \
                        mock.patch.object(M, 'maintenance_guard'), mock.patch.object(M, 'BUILD', build), \
                        mock.patch.object(M.shutil, 'rmtree', stop_cleanup), \
                        mock.patch.object(M, 'verify') as verify, contextlib.ExitStack() as overrides:
                    if state == 'early':
                        overrides.enter_context(mock.patch.object(M, 'guarded', side_effect=build_error))
                    with self.assertRaises(OSError) as raised:
                        M.candidate('test')
                    self.assertIs(raised.exception, build_error if state == 'early' else cleanup_error)
                    verify.assert_not_called()
                    self.assertFalse(receipt.exists())
                    commands = [shlex.split(line) for line in stderr.getvalue().splitlines() if line.startswith('sudo ')]
                    if state == 'owned':
                        self.assertEqual(commands, [['sudo', 'python3', '-I', str(tool), 'verify', 'test']])
                        self.assertEqual(image.stat().st_nlink, 1, 'verify requires a single-link candidate')
                        self.assertEqual(image.read_bytes(), b'complete')
                    else:
                        self.assertEqual(commands, [])
                        if state == 'replaced':
                            self.assertEqual(image.read_bytes(), b'other')
                        elif state == 'early':
                            self.assertFalse(image.exists())
                image.unlink(missing_ok=True)

    def test_query_signal_at_spawn_handoff_reaps_the_child(self):
        # Trace the real Popen constructor's return, before its caller receives
        # the handle. This is the exact previously uncovered acquisition gap.
        constructor = subprocess.Popen.__init__.__code__
        old_trace = sys.gettrace()
        for signum in (signal.SIGINT, signal.SIGTERM):
            started = []
            def interrupted(sig, frame):
                raise KeyboardInterrupt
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
                        with self.assertRaises(KeyboardInterrupt):
                            M.query([sys.executable, '-c', 'import time; time.sleep(3)'])
                    finally:
                        sys.settrace(old_trace)
                    self.assertEqual(len(started), 1)
                    with self.assertRaises(ChildProcessError, msg='controller left its child waitable'):
                        os.waitid(os.P_PID, started[0].pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                    self.assertEqual(installed, {sig: signal.getsignal(sig) for sig in installed})
            finally:
                sys.settrace(old_trace)
                signal.signal(signum, old_handler)
                for process in started:
                    if process.poll() is None:
                        os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=2)
                    process.stdout.close()
                    process.stderr.close()

    def test_query_spawn_preserves_child_signal_mask_and_exec_disposition(self):
        blocked = sorted(int(sig) for sig in signal.pthread_sigmask(signal.SIG_BLOCK, []))
        script = ('import json,signal; print(json.dumps({'
                  '"blocked":sorted(int(s) for s in signal.pthread_sigmask(signal.SIG_BLOCK,[])),'
                  '"term":signal.getsignal(signal.SIGTERM)}))')
        previous = signal.signal(signal.SIGTERM, lambda sig, frame: None)
        try:
            result = json.loads(M.query([sys.executable, '-c', script]))
        finally:
            signal.signal(signal.SIGTERM, previous)
        self.assertEqual(result, {'blocked': blocked, 'term': 0})

    def test_query_force_kills_unresponsive_process_with_bounded_waits(self):
        real_popen = subprocess.Popen
        real_output = M.query_output
        started, timeouts = [], []
        marker = self.root / 'unresponsive.pid'
        def read_output(process, timeout, **kwargs):
            if not kwargs.get('stop_at_exit'):
                self.wait_for_child_ready(process, marker)
            else:
                kwargs['deadline'] = min(kwargs['deadline'], time.monotonic() + .1)
            return real_output(process, timeout, **kwargs)
        def spawn(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            started.append(process)
            real_wait = process.wait
            def cleanup():
                # Even a failing assertion must release the inert child. Check
                # ownership without relying on a possibly incorrect returncode.
                try:
                    state = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                except ChildProcessError:
                    return
                if state is None:
                    os.kill(process.pid, signal.SIGKILL)
                # waitid proved it is still our child even if a faulty wait
                # populated the returncode without collecting its status.
                process.returncode = None
                real_wait(timeout=5)
            self.addCleanup(cleanup)
            def record_wait(timeout=None):
                timeouts.append(timeout)
                return real_wait(timeout=timeout)
            process.wait = record_wait
            return process
        # Startup takes longer than the later .3 s capture timeout. That timeout
        # starts after readiness, which is announced only after SIG_IGN is set.
        script = ('import os,signal,time; from pathlib import Path; time.sleep(.5); '
                  'signal.signal(signal.SIGTERM,signal.SIG_IGN); '
                  'marker=Path(' + repr(str(marker)) + '); '
                  'temporary=marker.with_suffix(".tmp"); '
                  'temporary.write_text(str(os.getpid())); temporary.replace(marker); time.sleep(20)')
        with mock.patch.object(M.subprocess, 'Popen', side_effect=spawn), \
                mock.patch.object(M, 'query_output', side_effect=read_output):
            with self.assertRaises(subprocess.TimeoutExpired):
                M.query([sys.executable, '-c', script], timeout=.3)
        # poll() could reap the very child that query was expected to reap.
        self.assertEqual(started[0].returncode, -signal.SIGKILL)
        with self.assertRaises(ChildProcessError, msg='query left its child waitable'):
            os.waitid(os.P_PID, started[0].pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        self.assertTrue(started[0].stdout.closed)
        self.assertTrue(started[0].stderr.closed)
        self.assertEqual(timeouts, [5], 'use the full bounded reap wait after SIGKILL')

    def test_invalid_kernel_is_rejected_before_commands(self):
        for kernel in ('../kernel', '/tmp/kernel', 'x;touch bad', '-x', 'x y', ''):
            with self.subTest(kernel=kernel), mock.patch.object(M, 'maintenance_guard') as guard:
                with self.assertRaises(M.IntegrationError):
                    M.candidate(kernel)
                guard.assert_not_called()

    def setup_verification(self):
        M.install()
        result = {'schema': 1, 'status': 'verified', 'kernel': 'test',
                  'image_sha256': 'a' * 64, 'payload_sha256': 'b' * 64,
                  'payload_entries': 12, 'verification': 'static-only'}
        self.stack.enter_context(mock.patch.object(M, 'maintenance_guard'))
        return result

    def test_candidate_mount_rejected_before_hash_and_header(self):
        image, receipt = M.kernel_paths('test')
        (self.ram / 'tmp').mkdir(mode=0o700)
        self.ram.chmod(0o700)
        # Use the delivered verifier, redirecting only its fixed workspace to the fixture.
        source = (BASE / 'exitrd/candidate-verify.py').read_text() + f'\nRAM = Path({str(self.ram)!r})\n'
        self.stack.enter_context(mock.patch.dict(M.FILES, {'candidate-verify.py': source}))
        report = self.setup_verification()
        report['image_sha256'] = hashlib.sha256(b'candidate').hexdigest()
        base_mount = f'10 1 0:9 / {self.ram} rw,nodev - tmpfs tmpfs rw,noswap\n'
        file_mount = f'11 10 0:9 /other {image} rw,nodev - tmpfs tmpfs rw,noswap\n'
        real_lstat, real_fstat = Path.lstat, os.fstat
        real_read_text, real_read_bytes = Path.read_text, Path.read_bytes

        def root_owned(info, ancestor=False):
            values = list(info)
            values[stat.ST_UID] = 0
            if ancestor:
                values[stat.ST_MODE] = stat.S_IFDIR | 0o755
            return os.stat_result(values, {field: getattr(info, field) for field in ('st_mtime_ns', 'st_ctime_ns')})

        def fixture_lstat(path):
            return root_owned(real_lstat(path), path in self.ram.parents)

        def fixture_text(path, *args, **kwargs):
            if path == Path('/proc/self/mountinfo'):
                return mounts
            return real_read_text(path, *args, **kwargs)

        def read_bytes(path):
            if path == Path('/proc/swaps'):
                return b'Filename Type Size Used Priority\n'
            return real_read_bytes(path)

        with mock.patch.object(os, 'geteuid', return_value=0), \
                mock.patch.object(Path, 'lstat', fixture_lstat), \
                mock.patch.object(os, 'fstat', side_effect=lambda fd: root_owned(real_fstat(fd))), \
                mock.patch.object(Path, 'read_text', fixture_text), \
                mock.patch.object(Path, 'read_bytes', read_bytes):
            staged = 'umask 077; printf candidate > "$2/prova-$1.img"'
            legacy = 'umask 077; printf candidate > "$2/legacy-output"; ln "$2/legacy-output" ' + shlex.quote(str(image))
            for build in (None, staged, legacy):
                run = M.candidate if build else M.verify
                for bind in (True, False):
                    mounts = base_mount + (file_mount if bind else '')
                    if build is None:
                        image.write_bytes(b'candidate')
                        image.chmod(0o600)
                    with self.subTest(build=build, bind=bind), mock.patch.object(M, 'BUILD', build), \
                            mock.patch.object(hashlib, 'sha256', wraps=hashlib.sha256) as hashes, \
                            mock.patch.object(os, 'pread', wraps=os.pread) as reads, \
                            mock.patch.object(M, 'query', side_effect=['', json.dumps(report)]) as readers:
                        if bind:
                            with self.assertRaisesRegex(M.IntegrationError, 'tmpfs'):
                                run('test')
                            hashes.assert_not_called()
                            reads.assert_not_called()
                            readers.assert_not_called()
                            self.assertFalse(receipt.exists())
                            self.assertEqual(image.exists(), build is None)
                        else:
                            run('test')
                            self.assertTrue(hashes.called)
                            self.assertEqual([c.kwargs['operation'] for c in readers.call_args_list],
                                             ['Candidate header verification', 'Exitrd payload verification'])
                            self.assertEqual(json.loads(receipt.read_text()), report)
                    image.unlink(missing_ok=True)
                    receipt.unlink(missing_ok=True)

            image.write_bytes(b'candidate')
            image.chmod(0o600)
            def change_after_header(argv, **kwargs):
                if argv[0] == '/bin/bash':
                    image.write_bytes(b'rewritten')
                    return ''
                return json.dumps(report)
            with mock.patch.object(M, 'query', side_effect=change_after_header), \
                    self.assertRaisesRegex(M.IntegrationError, 'changed during verification'):
                M.verify('test')
            self.assertFalse(receipt.exists())

    def test_receipt_requires_both_header_and_exitrd_verification(self):
        result = self.setup_verification()
        with fixture_image_hash('a' * 64), mock.patch.object(M, 'query', side_effect=['', json.dumps(result)]) as query:
            M.verify('test')
        self.assertIn('verify_image "$1"', query.call_args_list[0].args[0][2])
        self.assertEqual(json.loads((self.ram / 'exitrd-checked-test.json').read_text()), result)
        self.assertFalse((self.ram / 'verified-test.sha256').exists())

    def test_header_failure_never_runs_verifier_or_creates_receipt(self):
        self.setup_verification()
        image, _ = M.kernel_paths('test')
        image.write_bytes(b'owner supplied this candidate')
        with fixture_image_hash('a' * 64), mock.patch.object(M, 'query', side_effect=M.IntegrationError('header mismatch')) as query:
            with self.assertRaises(M.IntegrationError):
                M.verify('test')
        self.assertEqual(query.call_count, 1)
        self.assertFalse((self.ram / 'exitrd-checked-test.json').exists())
        self.assertEqual(image.read_bytes(), b'owner supplied this candidate')

    def test_trial_diagnostics_identify_guard_and_header_without_stderr(self):
        M.install()
        failure = 'echo PRIVATE_TEST_BYTES >&2; exit 1'
        with mock.patch.object(M, 'GUARD', failure):
            with self.assertRaisesRegex(M.IntegrationError, 'Maintenance preflight') as caught:
                M.maintenance_guard('test')
        self.assertNotIn('PRIVATE_TEST_BYTES', str(caught.exception))
        with mock.patch.object(M, 'maintenance_guard'), fixture_image_hash('a' * 64), \
                mock.patch.object(M, 'HEADER_VERIFY', failure):
            with self.assertRaisesRegex(M.IntegrationError, 'Candidate header verification') as caught:
                M.verify('test')
        self.assertNotIn('PRIVATE_TEST_BYTES', str(caught.exception))

    def test_only_complete_known_verifier_failure_records_reach_the_diagnostic(self):
        M.install()
        reason = 'Installed source checksum differs from the build'
        known = json.dumps({'reason': reason, 'status': 'failed'}, sort_keys=True)
        for error, accepted in ((known, True), (known + '\nPRIVATE_TEST_BYTES', False),
                                (json.dumps({'reason': 'PRIVATE_TEST_BYTES', 'status': 'failed'}), False),
                                (known[:-1] + ', "reason": "PRIVATE_TEST_BYTES"}', False),
                                (known + '\n' * 1024, False)):
            script = 'import sys\nprint("PRIVATE_TEST_BYTES")\nprint(' + repr(error) + ', file=sys.stderr)\nsys.exit(1)\n'
            with self.subTest(error=error[:90], size=len(error)), mock.patch.dict(M.FILES, {'candidate-verify.py': script}), \
                    mock.patch.object(M, 'GUARD', 'true'), mock.patch.object(M, 'HEADER_VERIFY', 'true'), \
                    fixture_image_hash('a' * 64):
                (M.LIB / 'candidate-verify.py').write_text(script)
                with self.assertRaisesRegex(M.IntegrationError, 'Exitrd payload verification') as caught:
                    M.verify('test')
                self.assertEqual(reason in str(caught.exception), accepted)
                self.assertNotIn('PRIVATE_TEST_BYTES', str(caught.exception))

    def test_second_interrupt_before_owned_image_cleanup_keeps_first_cancellation(self):
        image, receipt = M.kernel_paths('test')
        self.setup_verification()
        first = KeyboardInterrupt('verification interrupted')
        delivered = []

        def interrupt(signum, frame):
            delivered.append((signum, image.exists()))
            if signum == signal.SIGINT:
                raise first
            raise KeyboardInterrupt('second interrupt')

        for sig in (signal.SIGINT, signal.SIGTERM):
            self.addCleanup(signal.signal, sig, signal.signal(sig, interrupt))

        capture = M.query_output

        def cancel_capture(*args, **kwargs):
            if not kwargs.get('stop_at_exit'):
                signal.raise_signal(signal.SIGINT)
            return capture(*args, **kwargs)

        # Interrupt the first handler line, before cleanup can mask signals.
        sent = []

        def interrupt_handoff(frame, event, arg):
            if (frame.f_code is M.verify.__code__ and event == 'line' and not sent
                    and sys.exc_info()[1] is first):
                sent.append(True)
                signal.raise_signal(signal.SIGTERM)
            return interrupt_handoff

        with image.open('xb') as built, fixture_image_hash(), \
                mock.patch.object(M, 'HEADER_VERIFY', 'exit 1'), \
                mock.patch.object(M, 'query_output', side_effect=cancel_capture):
            previous_trace = sys.gettrace()
            try:
                sys.settrace(interrupt_handoff)
                with self.assertRaises(KeyboardInterrupt) as error:
                    M.verify('test', built_image_fd=built.fileno())
            finally:
                sys.settrace(previous_trace)
        self.assertTrue(sent)
        self.assertFalse(image.exists(), 'failed candidate survived the second interrupt')
        self.assertFalse(receipt.exists())
        self.assertIs(error.exception, first)
        self.assertEqual(delivered, [(signal.SIGINT, True), (signal.SIGTERM, False)])

    def test_second_interrupt_during_owned_image_cleanup_preserves_verification_error(self):
        image, receipt = M.kernel_paths('test')
        first = KeyboardInterrupt('verification interrupted')
        owns_image = M.still_owns_image
        image_present_at_delivery = []

        def interrupt(signum, frame):
            image_present_at_delivery.append(image.exists())
            raise KeyboardInterrupt('interrupted during cleanup')

        def interrupt_ownership_check(fd, path):
            owned = owns_image(fd, path)
            signal.raise_signal(signal.SIGTERM)
            return owned

        previous = signal.signal(signal.SIGTERM, interrupt)
        self.addCleanup(signal.signal, signal.SIGTERM, previous)
        with image.open('xb') as built, mock.patch.object(M, 'check_candidate', side_effect=first), \
                mock.patch.object(M, 'still_owns_image', side_effect=interrupt_ownership_check), \
                self.assertRaises(KeyboardInterrupt) as error:
            M.verify('test', built_image_fd=built.fileno())
        self.assertFalse(image.exists())
        self.assertFalse(receipt.exists())
        self.assertEqual(image_present_at_delivery, [False])
        self.assertIs(error.exception, first)

    def test_full_verification_failure_releases_only_this_builds_image(self):
        result = self.setup_verification()
        (self.ram / 'tmp').mkdir()
        image, receipt = M.kernel_paths('test')
        result['image_sha256'] = hashlib.sha256(b'candidate').hexdigest()
        for legacy in (False, True):
            build = ('printf candidate > "$2/legacy-output"; ln "$2/legacy-output" ' + shlex.quote(str(image))
                     if legacy else 'printf candidate > "$2/prova-$1.img"')
            for replaced in (False, True):
                def fail_payload(argv, **kwargs):
                    if argv[0] == '/bin/bash':
                        return ''
                    if replaced:
                        replacement = self.ram / 'other-build'
                        replacement.write_bytes(b'owner copy')
                        replacement.replace(image)
                    raise M.IntegrationError('inert invalid payload')
                with self.subTest(legacy=legacy, replaced=replaced), mock.patch.object(M, 'BUILD', build), \
                        fixture_image_hash():
                    with mock.patch.object(M, 'query', side_effect=fail_payload), \
                            self.assertRaisesRegex(M.IntegrationError, 'invalid payload'):
                        M.candidate('test')
                    self.assertFalse(receipt.exists())
                    if replaced:
                        self.assertEqual(image.read_bytes(), b'owner copy')
                        with self.assertRaisesRegex(M.IntegrationError, 'Earlier material exists'):
                            M.candidate('test')
                    else:
                        self.assertFalse(image.exists())
                        with mock.patch.object(M, 'query', side_effect=['', json.dumps(result)]):
                            M.candidate('test')
                        self.assertEqual(image.read_bytes(), b'candidate')
                        self.assertEqual(json.loads(receipt.read_bytes()), result)
                        receipt.unlink()
                    image.unlink()

    def test_candidate_rejects_replacement_inode_even_with_identical_verified_bytes(self):
        result = self.setup_verification()
        (self.ram / 'tmp').mkdir()
        image, receipt = M.kernel_paths('test')
        replacement = self.ram / 'other-build'
        replacement.write_bytes(b'candidate')
        inode = replacement.stat().st_ino
        result['image_sha256'] = hashlib.sha256(replacement.read_bytes()).hexdigest()
        def verify_replacement(argv, **kwargs):
            if argv[0] == '/bin/bash':
                return ''
            replacement.replace(image)
            return json.dumps(result)
        with mock.patch.object(M, 'BUILD', 'printf candidate > "$2/prova-$1.img"'), \
                fixture_image_hash(), \
                mock.patch.object(M, 'query', side_effect=verify_replacement), \
                self.assertRaisesRegex(M.IntegrationError, 'no longer owns'):
            M.candidate('test')
        self.assertEqual(image.stat().st_ino, inode)
        self.assertFalse(receipt.exists())

    def test_candidate_keeps_verified_image_for_retry_if_report_write_fails(self):
        result = self.setup_verification()
        (self.ram / 'tmp').mkdir()
        image, receipt = M.kernel_paths('test')
        result['image_sha256'] = hashlib.sha256(b'candidate').hexdigest()
        with mock.patch.object(M, 'BUILD', 'printf candidate > "$2/prova-$1.img"'), \
                fixture_image_hash(), \
                mock.patch.object(M, 'query', side_effect=['', json.dumps(result)] * 2):
            with mock.patch.object(M, 'publish_report', side_effect=OSError('inert report write failure')), \
                    self.assertRaisesRegex(OSError, 'report write failure'):
                M.candidate('test')
            self.assertEqual(image.read_bytes(), b'candidate')
            self.assertFalse(receipt.exists())
            M.verify('test')
        self.assertEqual(json.loads(receipt.read_bytes()), result)

    def test_rebuilt_candidate_atomically_replaces_only_recognized_stale_receipt(self):
        first = self.setup_verification()
        receipt = self.ram / 'exitrd-checked-test.json'
        with fixture_image_hash('a' * 64), \
                mock.patch.object(M, 'query', side_effect=['', json.dumps(first)]):
            M.verify('test')
        image, _ = M.kernel_paths('test')
        (self.ram / 'tmp').mkdir()
        second = dict(first, image_sha256=hashlib.sha256(b'rebuilt').hexdigest())
        with mock.patch.object(M, 'BUILD', 'printf rebuilt > "$2/prova-$1.img"'), \
                fixture_image_hash(), \
                mock.patch.object(M, 'query', side_effect=['', json.dumps(second)]):
            M.candidate('test')
        self.assertEqual(image.read_bytes(), b'rebuilt')
        self.assertEqual(json.loads(receipt.read_text()), second)
        inode = receipt.stat().st_ino
        with fixture_image_hash(second['image_sha256']), \
                mock.patch.object(M, 'query', side_effect=['', json.dumps(second)]):
            M.verify('test')
        self.assertEqual(receipt.stat().st_ino, inode, 'identical report should be reused')

    def test_rebuilt_candidate_preserves_foreign_or_inconsistent_report(self):
        result = self.setup_verification()
        stale = dict(result, image_sha256='c' * 64)
        def encoded(report):
            return (json.dumps(report, indent=2, sort_keys=True) + '\n').encode()
        receipt = self.ram / 'exitrd-checked-test.json'
        for existing in (b'foreign file', b'{}', b'[' * 1200 + b']' * 1200,
                         encoded(dict(stale, kernel='other')),
                         encoded(dict(stale, schema=True)),
                         encoded(dict(stale, image_sha256='bad')),
                         encoded(dict(stale, payload_entries=True)),
                         encoded(dict(stale, payload_entries=0)),
                         encoded(dict(stale, unexpected=True)),
                         encoded(dict(result, payload_sha256='c' * 64))):
            with self.subTest(existing=existing):
                receipt.write_bytes(existing)
                with fixture_image_hash('a' * 64), \
                        mock.patch.object(M, 'query', side_effect=['', json.dumps(result)]):
                    with self.assertRaises(M.IntegrationError) as error:
                        M.verify('test')
                self.assertIn(str(receipt), str(error.exception))
                self.assertEqual(receipt.read_bytes(), existing)

    def test_trial_header_check_rejects_uefi_before_calling_lsinitrd(self):
        (self.ram / 'prova-test.img').write_bytes(b'MZfixture')
        script = r'''
source "$1"
DS_RAM=$2
ds_fresh_header() { return 0; }
ds_error() { printf '%s\n' "$*" >&2; }
lsinitrd() { touch "$DS_RAM/lsinitrd-called"; return 1; }
verify_image test
'''
        result = subprocess.run(['bash', '-p', '-c', script, 'test-header',
                                 str(BASE / 'exitrd/header-verify.sh'), str(self.ram)],
                                capture_output=True, timeout=5)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.ram / 'lsinitrd-called').exists())
        self.assertIn(b'standalone initramfs', result.stderr)

    def test_header_check_refuses_matching_output_from_failed_reads(self):
        image = self.ram / 'prova-test.img'
        image.touch()
        (self.ram / 'header.img').write_bytes(b'header')
        # A caller may test the function's status, which suppresses Bash errexit.
        script = r'''
source "$1"
DS_RAM=$2
failed=$3
ds_fresh_header() { [[ $failed != fresh ]]; }
ds_image_crypttab() { printf crypttab; [[ $failed != expected ]]; }
lsinitrd() {
    case "$1:$2" in
        -f:luks/header.img) printf header; [[ $failed != header ]] ;;
        -f:etc/crypttab) printf crypttab; [[ $failed != crypttab ]] ;;
        -m:*) printf '%s\n' 'Version:' i18n crypt systemd-cryptsetup qubes-pciback datashur-maint
              [[ $failed != modules ]] ;;
        -f:usr/lib/dracut/modules.txt)
              printf '%s\n' crypt systemd-cryptsetup qubes-pciback datashur-maint
              if [[ $failed != version_only ]]; then echo i18n; fi
              [[ $failed != modules ]] ;;
        *) return 2 ;;
    esac
}
if verify_image test; then exit 0; else exit 1; fi
'''
        for failed in ('none', 'fresh', 'header', 'crypttab', 'expected', 'modules', 'version_only'):
            with self.subTest(failed=failed):
                result = subprocess.run(['bash', '-p', '-eu', '-c', script, 'test-header',
                                         str(BASE / 'exitrd/header-verify.sh'), str(self.ram), failed],
                                        capture_output=True, timeout=5)
                self.assertEqual(result.returncode, int(failed != 'none'), result.stderr)

    def test_verification_passes_maintenance_lock_to_header_and_payload_readers(self):
        result = self.setup_verification()
        with fixture_image_hash('a' * 64), \
                mock.patch.object(M, 'query', side_effect=['', json.dumps(result)]) as query:
            M.verify('test', maintenance_lock_fd=37)
        self.assertEqual(query.call_args_list[0].kwargs.get('maintenance_lock_fd'), 37)
        self.assertEqual(query.call_args_list[1].kwargs.get('maintenance_lock_fd'), 37)
        payload_args = query.call_args_list[1].args[0]
        self.assertEqual(payload_args[payload_args.index('--maintenance-lock-fd') + 1], '37')
        self.assertTrue(query.call_args_list[1].kwargs['supervised'])
        self.assertIn('--supervised', query.call_args_list[1].args[0])

    def test_receipt_replacement_failure_retains_previous_report_and_allows_retry(self):
        first = self.setup_verification()
        second = dict(first, image_sha256='c' * 64)
        receipt = self.ram / 'exitrd-checked-test.json'
        M.publish_report(receipt, first)
        before = receipt.read_bytes()
        with mock.patch.object(M.os, 'replace', side_effect=OSError('inert replacement failure')):
            with self.assertRaisesRegex(OSError, 'inert replacement failure'):
                M.publish_report(receipt, second)
        self.assertEqual(receipt.read_bytes(), before)
        self.assertEqual(list(self.ram.glob('.v56-exitrd-report-*')), [])
        M.publish_report(receipt, second)
        self.assertEqual(json.loads(receipt.read_text()), second)
        self.assertEqual(receipt.stat().st_mode & 0o777, 0o600)

    def test_report_digest_must_match_the_checked_image(self):
        result = self.setup_verification()
        with fixture_image_hash('c' * 64), mock.patch.object(M, 'query', side_effect=['', json.dumps(result)]):
            with self.assertRaisesRegex(M.IntegrationError, 'Invalid verifier report'):
                M.verify('test')
        self.assertFalse((self.ram / 'exitrd-checked-test.json').exists())

    def test_malformed_success_reports_do_not_create_receipt(self):
        correct = self.setup_verification()
        for field, value in [('status','failed'), ('kernel','other'), ('verification','runtime'), ('payload_sha256',None)]:
            bad = dict(correct, **{field:value})
            with fixture_image_hash('a' * 64), mock.patch.object(M, 'query', side_effect=['', json.dumps(bad)]):
                with self.assertRaises(M.IntegrationError):
                    M.verify('test')
            self.assertFalse((self.ram / 'exitrd-checked-test.json').exists())

    def test_builder_timeout_kills_descendants_and_keeps_log_in_ram(self):
        proc = mock.Mock(pid=1234)
        proc.wait.return_value = 0
        log = self.ram / 'build.log'
        diagnostic = io.StringIO()
        with contextlib.redirect_stderr(diagnostic), \
                mock.patch.object(M.subprocess,'Popen',return_value=proc), \
                mock.patch.object(M, 'wait_for_exit', side_effect=subprocess.TimeoutExpired('inert',600)), \
                mock.patch.object(M.os,'killpg', side_effect=[None, ProcessLookupError()]) as kill:
            with self.assertRaises(subprocess.TimeoutExpired):
                M.guarded(['inert'], log)
            self.assertEqual(kill.call_args_list, [mock.call(1234, M.signal.SIGKILL), mock.call(1234, 0)])
        self.assertTrue(log.exists())
        self.assertIn(str(log), diagnostic.getvalue())

    def test_fixture_never_signals_a_group_after_external_reap(self):
        process = subprocess.Popen([sys.executable, '-c', 'pass'], start_new_session=True)
        self.assertEqual(os.waitpid(process.pid, 0), (process.pid, 0))
        with mock.patch.object(os, 'killpg') as send:
            stop_owned_session(process)
        send.assert_not_called()

    def test_unconfirmed_build_keeps_workspace_log_and_legacy_claim(self):
        M.install()
        parent = self.ram / 'tmp'
        parent.mkdir()
        real_spawn = subprocess.Popen
        for legacy, interrupt_wait in ((False, False), (True, True)):
            kernel = 'legacy' if legacy else 'current'
            image, receipt = M.kernel_paths(kernel)
            ready = self.ram / (kernel + '-ready')
            build = ('set -eu\nmkdir "$2/v56-exitrd.inert"\n'
                     'printf diagnostic > "$2/v56-exitrd.inert/metadata.json"\n'
                     'printf "building\\n"\n' +
                     ('printf partial > "$2/legacy-output"; ln "$2/legacy-output" ' + shlex.quote(str(image))
                      if legacy else 'printf partial > "$2/prova-$1.img"') +
                     '\nprintf %s "$2" > ' + shlex.quote(str(ready)) + '\nexec sleep 20')
            processes = []
            def spawn(*args, **kwargs):
                process = real_spawn(*args, **kwargs)
                processes.append(process)
                return process
            def unavailable(process, timeout, *, check_signals):
                deadline = time.monotonic() + 5
                while not ready.exists() or not ready.read_text():
                    if time.monotonic() >= deadline:
                        self.fail('builder did not prepare its workspace')
                    time.sleep(.005)
                raise subprocess.TimeoutExpired(process.args, timeout)
            def unconfirmed(process, timeout):
                if interrupt_wait:
                    os.kill(os.getpid(), signal.SIGINT)
                raise subprocess.TimeoutExpired(process.args, timeout)
            handler = signal.signal(signal.SIGINT, signal.default_int_handler)
            try:
                stderr = io.StringIO()
                with self.subTest(legacy=legacy, interrupt_wait=interrupt_wait), \
                        mock.patch.object(M, 'maintenance_guard'), mock.patch.object(M, 'BUILD', build), \
                        mock.patch.dict(M.SAFE_ENV, HOME=str(self.root)), \
                        mock.patch.object(real_spawn, 'wait', unconfirmed), \
                        mock.patch.object(M.subprocess, 'Popen', side_effect=spawn), \
                        mock.patch.object(M, 'wait_for_exit', side_effect=unavailable), \
                        contextlib.redirect_stderr(stderr):
                    with self.assertRaises((M.IntegrationError, subprocess.TimeoutExpired, KeyboardInterrupt)) as raised:
                        M.candidate(kernel)
                    scratch = Path(ready.read_text())
                    self.assertTrue(scratch.is_dir(), 'scratch deleted without a confirmed reap')
                    self.assertEqual((scratch / 'v56-exitrd.inert/metadata.json').read_text(), 'diagnostic')
                    if legacy:
                        self.assertTrue((scratch / 'legacy-output').samefile(image))
                    else:
                        self.assertFalse(image.exists())
                    self.assertFalse(receipt.exists())
                    self.assertIsInstance(raised.exception, M.IntegrationError)
                    self.assertIn(str(scratch), str(raised.exception))
                    log, = self.ram.glob('exitrd-build-' + kernel + '-*.log')
                    self.assertEqual(log.read_text(), 'building\n', 'diagnostics must wait for a stopped builder')
                    self.assertIn(str(log), str(raised.exception))
                    self.assertNotIn('Resume verification', stderr.getvalue())
            finally:
                signal.signal(signal.SIGINT, handler)
                for process in processes:
                    stop_owned_session(process)

    def test_guarded_signal_at_spawn_handoff_reaps_the_child(self):
        # Removing spawn deferral must make the inert child survive the return.
        constructor = subprocess.Popen.__init__.__code__
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            started = []
            def interrupted(sig, frame):
                raise KeyboardInterrupt
            old_handler = signal.signal(signum, interrupted)
            installed = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
            old_trace = sys.gettrace()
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
                        with self.assertRaises(KeyboardInterrupt):
                            M.guarded([sys.executable, '-c', 'import time; time.sleep(3)'],
                                      self.ram / f'handoff-{signum}.log')
                    finally:
                        sys.settrace(old_trace)
                    self.assertEqual(len(started), 1)
                    with self.assertRaises(ChildProcessError, msg='controller left its child waitable'):
                        os.waitid(os.P_PID, started[0].pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                    self.assertEqual(installed, {sig: signal.getsignal(sig) for sig in installed})
            finally:
                sys.settrace(old_trace)
                signal.signal(signum, old_handler)
                for process in started:
                    if process.poll() is None:
                        os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=2)

    def test_guarded_spawn_preserves_child_signal_state_and_log(self):
        blocked = sorted(int(sig) for sig in signal.pthread_sigmask(signal.SIG_BLOCK, []))
        script = ('import json,signal; print(json.dumps({'
                  '"blocked":sorted(int(s) for s in signal.pthread_sigmask(signal.SIG_BLOCK,[])),'
                  '"term":signal.getsignal(signal.SIGTERM)}))')
        previous = signal.signal(signal.SIGTERM, lambda sig, frame: None)
        log = self.ram / 'signal-state.log'
        try:
            M.guarded([sys.executable, '-c', script], log)
        finally:
            signal.signal(signal.SIGTERM, previous)
        self.assertEqual(json.loads(log.read_text()), {'blocked': blocked, 'term': 0})

    def test_guarded_spawn_failure_preserves_original_error(self):
        with self.assertRaises(FileNotFoundError):
            M.guarded([str(self.root / 'absent-executable')], self.ram / 'spawn-failure.log')

    def test_cli_has_no_activation_or_automatic_enable(self):
        for action in ('activate','enable','reboot','poweroff','finish'):
            with mock.patch.object(M.sys,'argv',['exitrd-r4.py',action]), mock.patch.object(M,'host_check') as host, contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(M.main(),2)
                host.assert_not_called()


class ProcessCancellationTests(SubreaperTestCase, IntegrationFixture):
    set_up_subreaper = IntegrationFixture.setUp

    def test_cancelled_real_module_reclaims_its_builder_products_and_keeps_diagnostics(self):
        M.install()
        scratch_parent = self.ram / 'tmp'
        previous = scratch_parent / 'v56-exitrd.previous'
        previous.mkdir(parents=True)
        (previous / 'raw.cpio').write_bytes(b'prior work')
        marker = self.ram / 'module-ready'
        common = self.root / 'common.sh'
        common.write_text((BASE / 'datashur/common.sh').read_text().replace(
            '/run/datashur-maint.lock', shlex.quote(str(self.root / 'maintenance.lock'))) + '\n' +
                          'DS_RAM=' + shlex.quote(str(self.ram)) + '\n' +
                          '\n'.join(name + '() { :; }' for name in
                                    ('ds_host', 'ds_boot', 'ds_swap', 'ds_ram', 'ds_crypttab',
                                     'ds_kernel', 'ds_fresh_header')) + '\n' +
                          'stat() { if [[ $2 == %u:%a ]]; then printf "0:700\\n"; else command stat "$@"; fi; }\n' +
                          'findmnt() { printf "%s\\n" "$DS_RAM"; }\n')
        builder = self.root / 'inert-builder.py'
        builder.write_text(
            'from pathlib import Path\nimport os,sys,time\n'
            'work=Path(sys.argv[sys.argv.index("--work")+1])\n'
            '(work / "builder/tmp/inner").mkdir(parents=True)\n'
            '(work / "builder/raw.cpio").write_bytes(b"raw archive" * 10000)\n'
            '(work / "payload.cpio").write_bytes(b"payload archive" * 10000)\n'
            '(work / "builder/tmp/inner/partial").write_bytes(b"partial archive" * 10000)\n'
            '(work / "metadata.json").write_text("inert metadata\\n")\n'
            '(work / "builder/dracut.log").write_text("inert dracut diagnostics\\n")\n'
            '(work / "unrelated-private-file").write_text("DO_NOT_COPY_THIS_FILE")\n'
            'print("outer build diagnostics", flush=True)\n'
            'marker=Path(' + repr(str(marker)) + ')\n'
            'temporary=marker.with_suffix(".tmp")\n'
            'temporary.write_text(f"{os.getpid()}\\n{work}")\ntemporary.replace(marker)\n'
            'time.sleep(20)\n')
        module = self.root / 'real-module.sh'
        module.write_text((BASE / 'exitrd/module-setup.sh').read_text()
                          .replace('/usr/local/lib/datashur-maint/common.sh', shlex.quote(str(common)))
                          .replace('/usr/local/lib/v56-exitrd/payload-builder.py', shlex.quote(str(builder))))
        # Keep BUILD, ds_build_guard, ds_output and module allocation real. Only
        # host/dracut operations and the builder payload are inert; cancellation
        # kills a real process group.
        build = ('dracut() {\n'
                 '  DRACUT_TMPDIR="$TMPDIR/dracut.stub"\n'
                 '  initdir="$DRACUT_TMPDIR/initdir"\n'
                 '  mkdir -p "$initdir"\n'
                 '  printf outer-private-header > "$initdir/header-copy"\n'
                 '  outfile="${@: -2:1}"\n'
                 '  install_items=()\n'
                 '  include_target=()\n'
                 '  kernel=test\n'
                 '  dfatal() { printf "unexpected fatal\\n"; }\n'
                 '  . ' + shlex.quote(str(module)) + '\n'
                 '  install\n'
                 '}\n' + M.BUILD.replace('/usr/local/lib/datashur-maint/common.sh',
                                           shlex.quote(str(common))))
        real_wait = M.wait_for_exit
        def cancel_when_ready(proc, timeout, check_signals=None):
            deadline = time.monotonic() + 5
            while not marker.exists():
                self.assertIsNone(os.waitid(os.P_PID, proc.pid,
                                            os.WEXITED | os.WNOWAIT | os.WNOHANG))
                if time.monotonic() >= deadline:
                    self.fail('real module did not create its builder products')
                time.sleep(.005)
            return real_wait(proc, .1, check_signals=check_signals)
        exited = None
        real_killpg = os.killpg
        def reap_worker_before_probe(pgid, sig):
            nonlocal exited
            if sig == 0 and exited is None and marker.exists():
                # wait_for_build_group has collected the leader. Act as init
                # only for this known orphan, without touching live workers.
                worker = int(marker.read_text().splitlines()[0])
                exited = os.waitid(os.P_PID, worker, os.WEXITED | os.WNOHANG)
            return real_killpg(pgid, sig)

        with mock.patch.object(M, 'maintenance_guard'), mock.patch.object(M, 'BUILD', build), \
                mock.patch.object(M, 'SAFE_ENV', dict(M.SAFE_ENV, HOME=str(self.root))), \
                mock.patch.object(M, 'wait_for_exit', side_effect=cancel_when_ready), \
                mock.patch.object(os, 'killpg', side_effect=reap_worker_before_probe):
            with self.assertRaises(subprocess.TimeoutExpired):
                M.candidate('test')
        self.assertEqual(set(scratch_parent.iterdir()), {previous})
        self.assertIsNotNone(exited, 'inert builder should have been adopted and reaped')
        worker, work = marker.read_text().splitlines()
        self.assertEqual((exited.si_pid, exited.si_code, exited.si_status),
                         (int(worker), os.CLD_KILLED, signal.SIGKILL))
        self.assertFalse(Path(work).exists())
        self.assertEqual((previous / 'raw.cpio').read_bytes(), b'prior work')
        self.assertFalse((self.ram / 'prova-test.img').exists())
        logs = list(self.ram.glob('exitrd-build-test-*.log'))
        self.assertEqual(len(logs), 1)
        diagnostics = logs[0].read_bytes()
        for expected in (b'outer build diagnostics', b'inert metadata', b'inert dracut diagnostics'):
            self.assertIn(expected, diagnostics)
        for excluded in (b'DO_NOT_COPY_THIS_FILE', b'outer-private-header', b'raw archive', b'payload archive'):
            self.assertNotIn(excluded, diagnostics)


    @contextlib.contextmanager
    def reader_release_pipe(self):
        reader, owner = os.pipe()
        try:
            yield reader
        finally:
            os.close(owner)
            os.close(reader)

    def test_query_timeout_allows_verifier_to_reap_separate_session_child(self):
        with self.reader_release_pipe() as fd:
            self.run_interrupted_verifier(subprocess.TimeoutExpired, fd)

    def test_query_interrupt_allows_verifier_to_reap_separate_session_child(self):
        with self.reader_release_pipe() as fd:
            self.run_interrupted_verifier(KeyboardInterrupt, fd)

    def test_fixture_releases_unannounced_reader_after_verifier_is_killed(self):
        reader_pid = reader_exited = None
        wait_for_marker = self.wait_for_child_ready
        def stop_verifier(process, marker):
            nonlocal reader_pid, reader_exited
            reader_pid = wait_for_marker(process, marker.with_suffix('.waiting'))
            reader_exited = self.stack.enter_context(watch_process(reader_pid))
            self.assertEqual(os.getsid(reader_pid), reader_pid)
            self.assertFalse(marker.exists(), 'reader announced readiness before release')
            os.kill(process.pid, signal.SIGKILL)
            raise RuntimeError('verifier stopped before readiness')
        with self.reader_release_pipe() as fd:
            with mock.patch.object(self, 'wait_for_child_ready', side_effect=stop_verifier), \
                    self.assertRaisesRegex(RuntimeError, 'verifier stopped before readiness'):
                self.run_interrupted_verifier(KeyboardInterrupt, fd, wait_for_eof=True)
            self.assertFalse(reader_exited(), 'reader exited while the release writer was still open')
        # This worker is the subreaper. The adopted reader retains its PID until this wait.
        self.assertTrue(reader_exited(2), 'fixture EOF left the reader running')
        exited = os.waitid(os.P_PID, reader_pid, os.WEXITED | os.WNOHANG)
        self.assertIsNotNone(exited, 'subreaper did not collect the adopted reader')
        self.assertEqual((exited.si_pid, exited.si_code, exited.si_status), (reader_pid, os.CLD_EXITED, 0))

    def run_interrupted_verifier(self, exception, reader_fd, *, wait_for_eof=False):
        marker = self.root / 'child.pid'
        verifier = self.root / 'inert-verifier.py'
        # Exercise the actual verifier signal handler and bounded child reader.
        # Startup deliberately takes longer than the later .6 s capture timeout.
        # The separate readiness wait finishes before that timeout starts.
        child_code = f'''import os, select, sys
from pathlib import Path
fd = int(sys.argv[1])
marker = Path({str(marker)!r})
temporary = marker.with_suffix(".tmp")
if {wait_for_eof!r}:
    temporary.write_text(str(os.getpid()))
    temporary.replace(marker.with_suffix(".waiting"))
    sys.exit(0 if os.read(fd, 1) == b"" else 1)
if select.select([fd], [], [], .8)[0]:
    sys.exit(0)
temporary.write_text(str(os.getpid()))
temporary.replace(marker)
select.select([fd], [], [], 20)
'''
        waited = self.root / 'reader-wait-status'
        verifier.write_text(
            'import importlib.util,sys\nfrom pathlib import Path\nsys.dont_write_bytecode=True\n'
            's=importlib.util.spec_from_file_location("v", ' + repr(str(BASE / 'exitrd/candidate-verify.py')) + ')\n'
            'v=importlib.util.module_from_spec(s); s.loader.exec_module(v)\n'
            'real_wait=v.subprocess.Popen.wait\n'
            'def record_wait(process, *args, **kwargs):\n'
            ' status=real_wait(process, *args, **kwargs)\n'
            f' Path({str(waited)!r}).write_text(f"{{process.pid}} {{status}}")\n'
            ' return status\n'
            'v.subprocess.Popen.wait=record_wait\n'
            'fd=int(sys.argv[1])\n'
            'v.verify_candidate=lambda *a: v.bounded_command([sys.executable,"-c",'
            + repr(child_code) + ',str(fd)],64,pass_fds=(fd,))\n'
            'sys.exit(v.main(["--image","inert","--kernel","inert"]))\n')
        real_output = M.query_output
        def read_output(process, timeout, **kwargs):
            nonlocal reader_reaped
            if not kwargs.get('stop_at_exit'):
                # Test cancellation of a ready reader, independently of startup.
                # query already owns the process handle if readiness fails.
                child_pid = self.wait_for_child_ready(process, marker)
                reader_reaped = self.stack.enter_context(watch_process(child_pid, reaped=True))
                if exception is KeyboardInterrupt:
                    raise KeyboardInterrupt
            return real_output(process, timeout, **kwargs)
        reader_reaped = None
        # The reader inherits only the read end at spawn. EOF releases it even
        # if the verifier dies before the fixture can learn its PID.
        with mock.patch.object(M, 'query_output', side_effect=read_output), self.assertRaises(exception):
            M.query([sys.executable, str(verifier), str(reader_fd)], timeout=.6,
                    maintenance_lock_fd=reader_fd)
        self.assertIsNotNone(reader_reaped, 'cancellation must follow child readiness')
        self.assertTrue(waited.exists(), 'verifier did not collect the reader exit status')
        self.assertEqual(waited.read_text(), f'{marker.read_text()} {-signal.SIGKILL}')
        self.assertTrue(reader_reaped(1), 'verifier child was not reaped after cancellation')


if __name__ == '__main__':
    unittest.main()
