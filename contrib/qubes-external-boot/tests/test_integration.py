"""Trial controller tests with inert files and mocked host/maintenance commands."""
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import signal
import sys
import time
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

BASE = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('integration_under_test', BASE / 'integrate.py')
M = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(M)
NAMES = ('payload-builder.py', 'candidate-verify.py', 'header-verify.sh', 'stage-exitrd.sh', 'module-setup.sh')


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='exitrd-integration-inert-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ram = self.root / 'ram'
        self.ram.mkdir()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        for name, value in {'LIB': self.root / 'lib', 'MOD': self.root / 'module',
                            'AUTO': self.root / 'autoconf', 'RAM': self.ram,
                            'FILES': {n: '# inert ' + n + '\n' for n in NAMES}}.items():
            self.stack.enter_context(mock.patch.object(M, name, value))
        # The test directories belong to the unprivileged test user; production
        # root/path permission guards are not disabled in the delivery.
        self.stack.enter_context(mock.patch.object(M, 'trusted_parents'))
        self.stack.enter_context(mock.patch.object(M, 'trusted_bytes', side_effect=lambda p, **kw: p.read_bytes()))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))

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

    def test_prior_candidate_or_receipt_prevents_build(self):
        M.install()
        for name in ('prova-test.img', 'exitrd-checked-test.json', 'verified-test.sha256'):
            existing = self.ram / name
            existing.write_text('preserve')
            with mock.patch.object(M, 'maintenance_guard'), mock.patch.object(M, 'guarded') as build:
                with self.assertRaises(M.IntegrationError):
                    M.candidate('test')
                build.assert_not_called()
            self.assertEqual(existing.read_text(), 'preserve')
            existing.unlink()

    def test_failed_build_retry_keeps_distinct_logs(self):
        M.install()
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

    def test_query_timeout_allows_verifier_to_reap_separate_session_child(self):
        self.run_interrupted_verifier(subprocess.TimeoutExpired)

    def test_query_interrupt_allows_verifier_to_reap_separate_session_child(self):
        self.run_interrupted_verifier(KeyboardInterrupt)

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

    def run_interrupted_verifier(self, exception):
        marker = self.root / 'child.pid'
        verifier = self.root / 'inert-verifier.py'
        # Exercise the actual verifier signal handler and bounded child reader.
        # Startup deliberately takes longer than the later .6 s capture timeout.
        # The separate readiness wait finishes before that timeout starts.
        child_code = ('import os,time; from pathlib import Path; time.sleep(.8); '
                      'marker=Path(' + repr(str(marker)) + '); '
                      'temporary=marker.with_suffix(".tmp"); '
                      'temporary.write_text(str(os.getpid())); temporary.replace(marker); time.sleep(20)')
        verifier.write_text(
            'import importlib.util,sys\n'
            's=importlib.util.spec_from_file_location("v", ' + repr(str(BASE / 'exitrd/candidate-verify.py')) + ')\n'
            'v=importlib.util.module_from_spec(s); s.loader.exec_module(v)\n'
            'v.verify_candidate=lambda *a: v.bounded_command([sys.executable,"-c",' + repr(child_code) + '],64)\n'
            'sys.exit(v.main(["--image","inert","--kernel","inert"]))\n')
        real_output = M.query_output
        def read_output(process, timeout, **kwargs):
            nonlocal child_pid, child_handle
            if not kwargs.get('stop_at_exit'):
                # Test cancellation of a ready reader, independently of startup.
                # query already owns the process handle if readiness fails.
                child_pid = self.wait_for_child_ready(process, marker)
                child_handle = os.pidfd_open(child_pid)
                if exception is KeyboardInterrupt:
                    raise KeyboardInterrupt
            return real_output(process, timeout, **kwargs)
        child_pid = child_handle = None
        try:
            with mock.patch.object(M, 'query_output', side_effect=read_output), self.assertRaises(exception):
                M.query([sys.executable, str(verifier)], timeout=.6)
            self.assertIsNotNone(child_pid, 'cancellation must follow child readiness')
            state = Path('/proc') / str(child_pid) / 'stat'
            self.assertFalse(state.exists(), 'verifier child was not reaped after the outer timeout')
        finally:
            if child_handle is not None:
                try:
                    signal.pidfd_send_signal(child_handle, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                finally:
                    os.close(child_handle)

    def test_query_signal_at_spawn_handoff_reaps_the_child(self):
        # Trace the real Popen constructor's return, before its caller receives
        # the handle. This is the exact previously uncovered acquisition gap.
        constructor = subprocess.Popen.__init__.__code__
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
                        sys.settrace(None)
                    self.assertEqual(len(started), 1)
                    self.assertIsNotNone(started[0].poll(), 'child escaped before query acquired its handle')
                    self.assertEqual(installed, {sig: signal.getsignal(sig) for sig in installed})
            finally:
                sys.settrace(None)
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
                timeout = min(timeout, .1)
            return real_output(process, timeout, **kwargs)
        def spawn(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            started.append(process)
            real_wait = process.wait
            def short_wait(timeout=None):
                timeouts.append(timeout)
                return real_wait(timeout=min(timeout, .1) if timeout is not None else None)
            process.wait = short_wait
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
        self.assertEqual(started[0].poll(), -signal.SIGKILL)
        self.assertTrue(started[0].stdout.closed)
        self.assertTrue(started[0].stderr.closed)
        self.assertTrue(timeouts)
        self.assertNotIn(None, timeouts, 'cleanup must never enter an unbounded Popen context wait')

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
                  'verification': 'static-only'}
        self.stack.enter_context(mock.patch.object(M, 'maintenance_guard'))
        return result

    def test_receipt_requires_both_header_and_exitrd_verification(self):
        result = self.setup_verification()
        with mock.patch.object(M, 'image_digest', return_value='a' * 64), mock.patch.object(M, 'query', side_effect=['', json.dumps(result)]) as query:
            M.verify('test')
        self.assertIn('verify_image "$1"', query.call_args_list[0].args[0][2])
        self.assertEqual(json.loads((self.ram / 'exitrd-checked-test.json').read_text()), result)
        self.assertFalse((self.ram / 'verified-test.sha256').exists())

    def test_header_failure_never_runs_verifier_or_creates_receipt(self):
        self.setup_verification()
        with mock.patch.object(M, 'image_digest', return_value='a' * 64), mock.patch.object(M, 'query', side_effect=M.IntegrationError('header mismatch')) as query:
            with self.assertRaises(M.IntegrationError):
                M.verify('test')
        self.assertEqual(query.call_count, 1)
        self.assertFalse((self.ram / 'exitrd-checked-test.json').exists())

    def test_drift_between_header_and_exitrd_checks_rejects_receipt(self):
        result = self.setup_verification()
        for hashes, returned in ((['a'*64, 'c'*64], result), (['c'*64], result)):
            with mock.patch.object(M, 'image_digest', side_effect=hashes), mock.patch.object(M, 'query', side_effect=['', json.dumps(returned)]):
                with self.assertRaises(M.IntegrationError):
                    M.verify('test')
            self.assertFalse((self.ram / 'exitrd-checked-test.json').exists())

    def test_malformed_success_reports_do_not_create_receipt(self):
        correct = self.setup_verification()
        for field, value in [('status','failed'), ('kernel','other'), ('verification','runtime'), ('payload_sha256',None)]:
            bad = dict(correct, **{field:value})
            with mock.patch.object(M, 'image_digest', return_value='a'*64), mock.patch.object(M, 'query', side_effect=['', json.dumps(bad)]):
                with self.assertRaises(M.IntegrationError):
                    M.verify('test')
            self.assertFalse((self.ram / 'exitrd-checked-test.json').exists())

    def test_builder_timeout_kills_descendants_and_keeps_log_in_ram(self):
        proc = mock.Mock(pid=1234)
        proc.wait.return_value = 0
        with mock.patch.object(M.subprocess,'Popen',return_value=proc), \
                mock.patch.object(M, 'wait_for_exit', side_effect=subprocess.TimeoutExpired('inert',600)), \
                mock.patch.object(M.os,'killpg') as kill:
            with self.assertRaises(subprocess.TimeoutExpired):
                M.guarded(['inert'],self.ram/'build.log')
            kill.assert_called_once_with(1234,M.signal.SIGKILL)
        self.assertTrue((self.ram/'build.log').exists())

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
                    self.assertIsNotNone(started[0].poll(), 'build child escaped before guarded acquired its handle')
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


if __name__ == '__main__':
    unittest.main()
