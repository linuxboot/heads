"""Build cancellation keeps ownership of its real inert process-group leader."""
import contextlib
import importlib.util
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

BASE = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('guarded_under_test', BASE / 'integrate.py')
M = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(M)


class GuardedCleanupTests(unittest.TestCase):
    def setUp(self):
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
            self.events.append((pid, 'signal'))
            # Record a regression without actually signalling a released PGID.
            if pid not in self.reaped:
                return self.real_killpg(pid, signum)

        self.stack.enter_context(mock.patch.object(M.subprocess, 'Popen', side_effect=spawn))
        self.stack.enter_context(mock.patch.object(M.os, 'waitpid', side_effect=waitpid))
        self.stack.enter_context(mock.patch.object(M.os, 'killpg', side_effect=killpg))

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


if __name__ == '__main__':
    unittest.main()
