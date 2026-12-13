"""Build cancellation keeps ownership of its real inert process-group leader."""
import contextlib
import importlib.util
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

BASE = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('guarded_under_test', BASE / 'integrate.py')
M = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(M)


if __package__:
    from .fork_fixture import SubreaperTestCase
else:
    from fork_fixture import SubreaperTestCase


class GuardedCleanupTests(SubreaperTestCase):
    def set_up_subreaper(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='exitrd-guarded-inert-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.processes, self.events, self.reaped = [], [], set()
        self.real_killpg = os.killpg
        real_popen, real_waitpid = subprocess.Popen, os.waitpid
        self.addCleanup(self.cleanup_processes)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)

        def spawn(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            self.processes.append(process)
            return process

        def waitpid(pid, options):
            result = real_waitpid(pid, options)
            if any(p.pid == pid for p in self.processes):
                if result[0] == pid:
                    self.reaped.add(pid)
                    self.events.append((pid, 'reap'))
            return result

        def killpg(pid, signum):
            if signum == 0:
                return self.real_killpg(pid, 0)
            # Popen.poll() can reap through Python's original waitpid binding.
            # Only a child retained by this fixture still owns the group number.
            try:
                os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            except ChildProcessError:
                self.events.append((pid, 'signal-after-reap'))
                return
            self.events.append((pid, 'signal'))
            return self.real_killpg(pid, signum)

        self.stack.enter_context(mock.patch.object(M.subprocess, 'Popen', side_effect=spawn))
        self.stack.enter_context(mock.patch.object(M.os, 'waitpid', side_effect=waitpid))
        self.stack.enter_context(mock.patch.object(M.os, 'killpg', side_effect=killpg))

    def wait_for(self, predicate, message):
        deadline = time.monotonic() + 5
        while not predicate():
            if time.monotonic() >= deadline:
                self.fail(message)
            time.sleep(.005)

    def cleanup_processes(self):
        for process in self.processes:
            if process.poll() is None:
                self.real_killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)

    def assert_signal_before_reap(self, process):
        self.assertEqual([event for pid, event in self.events if pid == process.pid],
                         ['signal', 'reap'],
                         'build cleanup must signal its owned group before reaping the leader')
        self.assertIsNotNone(process.returncode)

    def test_fixture_refuses_to_signal_group_released_by_popen(self):
        process = subprocess.Popen([sys.executable, '-c', 'pass'], start_new_session=True)
        self.wait_for(lambda: os.waitid(os.P_PID, process.pid,
                                       os.WEXITED | os.WNOWAIT | os.WNOHANG),
                      'inert process did not exit before poll')
        self.assertEqual(process.poll(), 0)
        with mock.patch.object(self, 'real_killpg') as direct:
            os.killpg(process.pid, signal.SIGTERM)
            direct.assert_not_called()
        self.assertIn((process.pid, 'signal-after-reap'), self.events)

    def test_real_build_timeout_kills_descendant_before_fixture_cleanup(self):
        marker = self.root / 'descendant-ready'
        log = self.root / 'timeout.log'
        code = ('import os,signal,time; from pathlib import Path\n'
                'print("inert build diagnostics", flush=True)\n'
                'child=os.fork()\n'
                'if child == 0:\n'
                ' signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
                ' marker=Path(' + repr(str(marker)) + ')\n'
                ' temporary=marker.with_suffix(".tmp")\n'
                ' temporary.write_text(str(os.getpid())); temporary.replace(marker)\n'
                'time.sleep(20)\n')
        real_wait_for_exit = M.wait_for_exit
        descendant = None
        def short_wait(process, timeout, check_signals=None):
            nonlocal descendant
            # Readiness is established after guarded owns the leader. The real
            # timeout starts only once the TERM-ignoring descendant exists.
            self.wait_for(marker.exists, 'inert build descendant never became ready')
            descendant = int(marker.read_text())
            return real_wait_for_exit(process, .1, check_signals=check_signals)
        # This test is the orphan's subreaper. Collect its real exit status
        # as init would, so that a dead zombie cannot keep its group present.
        exited = None
        real_killpg = self.real_killpg
        def reap_descendant_then_probe(pid, signum):
            nonlocal exited
            if signum == 0 and exited is None:
                exited = os.waitid(os.P_PID, descendant, os.WEXITED | os.WNOHANG)
            return real_killpg(pid, signum)
        with mock.patch.object(M, 'wait_for_exit', side_effect=short_wait), \
                mock.patch.object(self, 'real_killpg', side_effect=reap_descendant_then_probe):
            with self.assertRaises(subprocess.TimeoutExpired):
                M.guarded([sys.executable, '-c', code], log)
        self.assertIsNotNone(exited, 'descendant still alive after cleanup')
        self.assertEqual((exited.si_code, exited.si_status), (os.CLD_KILLED, signal.SIGKILL))
        self.assert_signal_before_reap(self.processes[-1])
        self.assertEqual(log.read_bytes(), b'inert build diagnostics\n')

    def test_build_with_live_worker_after_leader_reap_retains_workspace(self):
        marker = self.root / 'worker-ready'
        (self.root / 'tmp').mkdir()
        code = ('import os,sys,time; from pathlib import Path\n'
                'scratch = Path(sys.argv[1])\n'
                '(scratch / "prova-test.img").write_bytes(b"partial")\n'
                'if os.fork() == 0:\n'
                ' Path(' + repr(str(marker)) + ').write_text(str(os.getpid()))\n'
                'time.sleep(20)\n')
        build = 'exec ' + shlex.join([sys.executable, '-c', code]) + ' "$2"'
        def timed_out(process, timeout, check_signals):
            self.wait_for(lambda: marker.exists() and marker.read_text(),
                          'inert worker did not become ready')
            raise subprocess.TimeoutExpired(process.args, timeout)
        def delayed_worker(pid, signum):
            if signum == signal.SIGKILL:
                # Model SIGKILL pending during I/O. Only the leader exits yet.
                os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                return os.kill(pid, signal.SIGKILL)
            self.assertEqual(signum, 0)
            return self.real_killpg(pid, 0)
        with mock.patch.object(M, 'wait_for_exit', side_effect=timed_out), \
                mock.patch.object(M.os, 'killpg', side_effect=delayed_worker), \
                mock.patch.object(M, 'BUILD_STOP_TIMEOUT', .1), \
                mock.patch.object(M, 'BUILD', build), mock.patch.object(M, 'RAM', self.root), \
                mock.patch.object(M, 'AUTO', self.root / '98-v56-exitrd.conf'), \
                mock.patch.object(M, 'maintenance_guard'), mock.patch.object(M, 'check_components'):
            with self.assertRaises(M.BuildNotStopped) as caught:
                M.candidate('test')
        scratch, = (self.root / 'tmp').iterdir()
        log, = self.root.glob('exitrd-build-test-*.log')
        self.assertIn(str(scratch), str(caught.exception))
        self.assertIn(str(log), str(caught.exception))
        self.assertEqual((scratch / 'prova-test.img').read_bytes(), b'partial')
        self.assertFalse((self.root / 'prova-test.img').exists())
        self.assertIsNotNone(self.processes[-1].returncode, 'leader still unreaped')
        worker = int(marker.read_text())
        self.assertIsNone(os.waitid(os.P_PID, worker, os.WEXITED | os.WNOHANG | os.WNOWAIT))

    def test_failed_build_signals_group_before_reaping_leader(self):
        for code, status in [('import sys; sys.exit(7)', 7),
                             ('import os,signal; os.kill(os.getpid(), signal.SIGTERM)', -15)]:
            with self.subTest(status=status):
                with self.assertRaisesRegex(M.IntegrationError, r'\(' + str(status) + r'\)'):
                    M.guarded([sys.executable, '-c', code], self.root / ('failed-' + str(status)))
                self.assert_signal_before_reap(self.processes[-1])

    def test_interrupt_cannot_reap_exiting_leader_before_group_signal(self):
        release = self.root / 'release'
        code = ('import time; from pathlib import Path\n'
                'deadline=time.monotonic()+5\n'
                'while not Path(' + repr(str(release)) + ').exists():\n'
                ' if time.monotonic() >= deadline: raise SystemExit(91)\n'
                ' time.sleep(.005)\n')
        real_wait_for_exit = M.wait_for_exit
        def observe_exit(process):
            release.write_text('exit now')
            exited = real_wait_for_exit(process, 5)
            self.assertEqual((exited.si_code, exited.si_status), (os.CLD_EXITED, 0))
            self.assertNotIn(process.pid, self.reaped, 'exit observation must retain leader ownership')
        self.run_interrupted_build(code, before_signal=observe_exit)
        self.assert_signal_before_reap(self.processes[-1])

    def test_cancellation_after_exit_observation_precedes_success_reap(self):
        real_wait_for_exit = M.wait_for_exit
        observed = []
        def cancel_after_wait(process, timeout, check_signals=None):
            exited = real_wait_for_exit(process, timeout, check_signals=check_signals)
            self.assertEqual((exited.si_code, exited.si_status), (os.CLD_EXITED, 0))
            self.assertNotIn(process.pid, self.reaped, 'completed wait must not reap the leader')
            observed.append(process.pid)
            # Queue after the real helper's final signal check and WNOWAIT
            # observation, before guarded establishes successful completion.
            os.kill(os.getpid(), signal.SIGINT)
            return exited
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        try:
            with mock.patch.object(M, 'wait_for_exit', side_effect=cancel_after_wait), \
                    self.assertRaises(KeyboardInterrupt):
                M.guarded([sys.executable, '-c', 'pass'], self.root / 'completed-wait')
        finally:
            signal.signal(signal.SIGINT, previous)
        self.assertEqual(observed, [self.processes[0].pid])
        self.assert_signal_before_reap(self.processes[0])

    def test_second_handled_signal_at_cleanup_entry_cannot_skip_termination(self):
        delivered = []
        def at_cleanup_entry(frame, event, arg):
            if (frame.f_code is M.guarded.__code__ and event == 'line'
                    and isinstance(sys.exc_info()[1], KeyboardInterrupt) and not delivered):
                delivered.append(signal.SIGTERM)
                os.kill(os.getpid(), signal.SIGTERM)
            return at_cleanup_entry
        previous_trace = sys.gettrace()
        try:
            sys.settrace(at_cleanup_entry)
            self.run_interrupted_build('import time; time.sleep(20)')
        finally:
            sys.settrace(previous_trace)
        self.assertEqual(delivered, [signal.SIGTERM])
        self.assert_signal_before_reap(self.processes[-1])

    def run_interrupted_build(self, code, before_signal=None):
        real_wait_for_exit = M.wait_for_exit
        def interrupt_when_waiting(process, timeout, check_signals=None):
            if before_signal is not None:
                before_signal(process)
            else:
                self.assertIsNone(os.waitid(os.P_PID, process.pid,
                                            os.WEXITED | os.WNOWAIT | os.WNOHANG),
                                  'sleeping child must still be live before cancellation')
            # The main thread owns the child and guarded's deferral is active.
            # Queue cancellation only after observing the intended child state,
            # then let the real wait dispatch it. No late sender can outlive
            # failure cleanup or restored signal handlers.
            os.kill(os.getpid(), signal.SIGINT)
            return real_wait_for_exit(process, timeout, check_signals=check_signals)
        def interrupted(signum, frame):
            raise KeyboardInterrupt
        previous = {sig: signal.signal(sig, interrupted) for sig in (signal.SIGINT, signal.SIGTERM)}
        try:
            with mock.patch.object(M, 'wait_for_exit', side_effect=interrupt_when_waiting), \
                    self.assertRaises(KeyboardInterrupt):
                M.guarded([sys.executable, '-c', code], self.root / 'interrupted')
        finally:
            for signum, handler in previous.items():
                signal.signal(signum, handler)


class FixtureEnvironmentTests(unittest.TestCase):
    def test_guardian_propagates_worker_result_with_ignored_sigchld(self):
        SubreaperTestCase.require_proc_children()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'inert_verdict.py').write_text(
                'from fork_fixture import SubreaperTestCase\n'
                'from pathlib import Path\n'
                'import os\n'
                'class Verdict(SubreaperTestCase):\n'
                '    def set_up_subreaper(self): pass\n'
                '    def test_sample(self):\n'
                '        mode = os.environ["CASE_MODE"]\n'
                '        Path(os.environ["DID_RUN"]).write_text(mode)\n'
                '        if mode == "fail": self.fail("intentional failure")\n'
                '        if mode == "skip": self.skipTest("intentional skip")\n')
            launcher = ('import signal,unittest; from inert_verdict import Verdict; '
                        'signal.signal(signal.SIGCHLD, signal.SIG_IGN); '
                        'r=unittest.TextTestRunner().run(Verdict("test_sample")); '
                        'assert signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN\n'
                        'if not r.wasSuccessful(): raise SystemExit(1)\n'
                        'raise SystemExit(77 if r.skipped else 0)')
            env = dict(os.environ, PYTHONPATH=os.pathsep.join((directory, str(Path(__file__).parent.resolve()))))
            for mode, status, message in [('fail', 1, 'intentional failure'),
                                          ('skip', 77, 'skipped=1'), ('pass', 0, 'OK')]:
                marker = root / mode
                with self.subTest(mode=mode):
                    result = subprocess.run([sys.executable, '-B', '-c', launcher], cwd=root,
                                            env=dict(env, CASE_MODE=mode, DID_RUN=str(marker)),
                                            capture_output=True, text=True, timeout=15)
                    self.assertEqual(marker.read_text(), mode)
                    self.assertEqual(result.returncode, status, result.stderr)
                    self.assertIn(message, result.stderr)

    def test_unavailable_proc_child_list_skips_before_guardian_starts(self):
        case = SubreaperTestCase()
        children = Path('/proc/self/task') / str(os.getpid()) / 'children'
        for error in (FileNotFoundError, PermissionError):
            with self.subTest(error=error.__name__), \
                    mock.patch.object(Path, 'read_text', autospec=True, side_effect=error) as read, \
                    mock.patch.object(subprocess, 'Popen', side_effect=AssertionError('unexpected guardian')) as spawn:
                with self.assertRaisesRegex(unittest.SkipTest, 'procfs child list'):
                    case._callTestMethod(self.test_unavailable_proc_child_list_skips_before_guardian_starts)
                read.assert_called_once_with(children)
                spawn.assert_not_called()
                with self.assertRaisesRegex(unittest.SkipTest, 'procfs child list'):
                    self.test_guardian_propagates_worker_result_with_ignored_sigchld()
                spawn.assert_not_called()

    def test_ignoring_launcher_still_exercises_worker_ctrl_c_cleanup(self):
        if __package__:
            from .test_datashur_cli import ReviewFixTests
        else:
            from test_datashur_cli import ReviewFixTests
        real_popen = subprocess.Popen
        bootstrap = ('import os, signal, sys; signal.signal(signal.SIGINT, signal.SIG_IGN); '
                     'os.execv(sys.argv[1], sys.argv[1:])')

        def ignoring_launcher(command, **kwargs):
            return real_popen([sys.executable, '-I', '-B', '-c', bootstrap, *command], **kwargs)

        case = ReviewFixTests('test_ctrl_c_at_spawn_reaps_the_new_session')
        original_handler = signal.getsignal(signal.SIGINT)
        with mock.patch.object(subprocess, 'Popen', side_effect=ignoring_launcher):
            case._callTestMethod(case.test_ctrl_c_at_spawn_reaps_the_new_session)
        self.assertIs(signal.getsignal(signal.SIGINT), original_handler)


if __name__ == '__main__':
    unittest.main()
