"""Real inert-process regressions for the controller's cancellation lifecycle."""
import ctypes
import errno
import importlib.util
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

BASE = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('query_under_test', BASE / 'integrate.py')
M = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(M)


class QueryCleanupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='exitrd-query-inert-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        # Adopt only the inert grandchildren if a regression kills their parent.
        # This lets the test clean up the failure without leaving orphan zombies.
        self.libc = ctypes.CDLL(None, use_errno=True)
        previous = ctypes.c_int()
        if self.libc.prctl(37, ctypes.byref(previous), 0, 0, 0) != 0:
            self.fail('cannot read test subreaper state')
        if self.libc.prctl(36, 1, 0, 0, 0) != 0:
            self.fail('cannot enable test subreaper')
        self.addCleanup(self.libc.prctl, 36, previous.value, 0, 0, 0)

    def wait_for(self, predicate, message):
        deadline = time.monotonic() + 5
        while not predicate():
            if time.monotonic() >= deadline:
                self.fail(message)
            time.sleep(.005)

    def direct_children(self):
        children = Path('/proc/self/task') / str(os.getpid()) / 'children'
        return {int(pid) for pid in children.read_text().split()}

    def cleanup_child(self, pid, deadline=None):
        deadline = time.monotonic() + 5 if deadline is None else deadline
        try:
            reaped, _ = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            return
        if reaped:
            return
        # A live adopted child remains ours until reaped, reserving its PID.
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        while True:
            try:
                if os.waitpid(pid, os.WNOHANG)[0]:
                    return
            except ChildProcessError:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.fail('inert child did not exit within the cleanup deadline')
            time.sleep(min(.005, remaining))

    def cleanup_fixture(self, processes, existing_children):
        try:
            for process in processes:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
        finally:
            # Tests run synchronously: only this fixture creates new children.
            # A child adopted by the subreaper may never have written its marker.
            # Preserve children that existed before this fixture began.
            deadline = time.monotonic() + 5
            while True:
                adopted = self.direct_children() - existing_children
                if not adopted:
                    break
                for pid in adopted:
                    self.cleanup_child(pid, deadline)
                if time.monotonic() >= deadline and self.direct_children() - existing_children:
                    self.fail('fixture descendants exceeded the cleanup deadline')

    def test_cleanup_child_does_not_signal_exited_or_reaped_children(self):
        for already_reaped in (False, True):
            with self.subTest(already_reaped=already_reaped):
                process = subprocess.Popen([sys.executable, '-c', 'pass'])
                try:
                    os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
                    if already_reaped:
                        process.wait(timeout=5)
                    with mock.patch.object(os, 'kill',
                                           side_effect=AssertionError('signal after child exit')):
                        self.cleanup_child(process.pid)
                    with self.assertRaises(ChildProcessError):
                        os.waitpid(process.pid, os.WNOHANG)
                finally:
                    process.wait(timeout=5)

    def test_success_drains_large_stdout_and_stderr_without_deadlock(self):
        code = ('import os; '
                'os.write(1, b"  " + b"x" * 131072); '
                'os.write(2, b"y" * 131072); os.write(1, b"  ")')
        self.assertEqual(M.query([sys.executable, '-c', code], timeout=5), 'x' * 131072)

    def test_nonzero_exit_remains_check_failure_without_group_signals(self):
        with mock.patch.object(M.os, 'killpg', wraps=os.killpg) as killpg:
            with self.assertRaises(M.IntegrationError) as raised:
                M.query([sys.executable, '-c', 'import sys; print("ignored"); sys.exit(7)'])
        self.assertIn('(exit 7)', str(raised.exception))
        killpg.assert_not_called()

    def test_closed_output_pipes_do_not_skip_waiting_for_process_exit(self):
        processes = []
        existing_children = self.direct_children()
        marker = self.root / 'closed-pipes'
        code = ('import os,time; from pathlib import Path; time.sleep(.4); '
                'os.close(1); os.close(2); '
                'Path(' + repr(str(marker)) + ').write_text("ready"); time.sleep(20)')
        real_popen, real_output = subprocess.Popen, M.query_output
        def read_output(process, timeout, **kwargs):
            if not kwargs.get('stop_at_exit'):
                self.wait_for(marker.exists, 'inert child never closed its pipes')
                self.assertIsNone(os.waitid(os.P_PID, process.pid,
                                           os.WEXITED | os.WNOWAIT | os.WNOHANG),
                                  'child exited before the capture deadline began')
            return real_output(process, timeout, **kwargs)
        def spawn(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            processes.append(process)
            return process
        try:
            with mock.patch.object(M.subprocess, 'Popen', side_effect=spawn), \
                    mock.patch.object(M, 'query_output', side_effect=read_output):
                with self.assertRaises(subprocess.TimeoutExpired):
                    M.query([sys.executable, '-c', code], timeout=.2)
            self.assertTrue(marker.exists(), 'child must close both pipes before testing its exit timeout')
            self.assertEqual(processes[0].returncode, -signal.SIGTERM)
        finally:
            self.cleanup_fixture(processes, existing_children)

    def test_signal_at_cleanup_entry_cannot_skip_termination(self):
        processes, delivered = [], []
        real_popen = subprocess.Popen
        def spawn(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            processes.append(process)
            return process
        def interrupted(sig, frame):
            raise KeyboardInterrupt
        def at_cleanup_entry(frame, event, arg):
            if (frame.f_code is M.query.__code__ and event == 'line'
                    and isinstance(sys.exc_info()[1], subprocess.TimeoutExpired)
                    and not delivered):
                delivered.append(signal.SIGTERM)
                os.kill(os.getpid(), signal.SIGTERM)
            return at_cleanup_entry
        previous = signal.signal(signal.SIGTERM, interrupted)
        try:
            with mock.patch.object(M.subprocess, 'Popen', side_effect=spawn):
                try:
                    sys.settrace(at_cleanup_entry)
                    with self.assertRaises(KeyboardInterrupt):
                        M.query([sys.executable, '-c', 'import time; time.sleep(20)'], timeout=.1)
                finally:
                    sys.settrace(None)
            self.assertEqual(delivered, [signal.SIGTERM])
            self.assertIsNotNone(processes[0].returncode,
                                 'query did not reap the child after cleanup')
        finally:
            sys.settrace(None)
            signal.signal(signal.SIGTERM, previous)
            for process in processes:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)

    def test_repeated_handled_signals_allow_separate_session_cleanup(self):
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=signum):
                self.check_repeated_signal(signum)

    def test_cleanup_signal_deadline_starts_after_delayed_child_readiness(self):
        readiness_confirmed, cleanup_observed = False, False
        real_wait = self.wait_for
        def ordered_wait(predicate, message):
            nonlocal readiness_confirmed, cleanup_observed
            if message == 'verifier never began child cleanup':
                self.assertTrue(readiness_confirmed, 'cleanup deadline began before child readiness')
                cleanup_observed = True
            real_wait(predicate, message)
            if message == 'inert child never became ready':
                readiness_confirmed = True
        with mock.patch.object(self, 'wait_for', side_effect=ordered_wait):
            self.check_repeated_signal(signal.SIGTERM, startup_delay=.5)
        self.assertTrue(cleanup_observed)

    def slow_verifier(self, name, startup_delay=0):
        marker = self.root / ('child-' + name)
        cleanup = self.root / ('cleanup-' + name)
        verifier = self.root / ('verifier-' + name + '.py')
        child_code = ('import os,time; from pathlib import Path; '
                      'time.sleep(' + repr(startup_delay) + '); '
                      'Path(' + repr(str(marker)) + ').write_text(str(os.getpid())); time.sleep(20)')
        verifier.write_text(
            'import importlib.util,sys,time\nfrom pathlib import Path\n'
            's=importlib.util.spec_from_file_location("v", ' + repr(str(BASE / 'exitrd/candidate-verify.py')) + ')\n'
            'v=importlib.util.module_from_spec(s); s.loader.exec_module(v)\n'
            'real_killpg=v.os.killpg\n'
            'def slow_cleanup(pid, signum):\n'
            ' Path(' + repr(str(cleanup)) + ').write_text("ready")\n'
            ' time.sleep(.4)\n'
            ' return real_killpg(pid, signum)\n'
            'v.os.killpg=slow_cleanup\n'
            'v.verify_candidate=lambda *a: v.bounded_command([sys.executable,"-c",' + repr(child_code) + '],64)\n'
            'sys.exit(v.main(["--image","inert","--kernel","inert"]))\n')
        return marker, cleanup, verifier

    def test_selector_failure_preserves_grace_original_error_and_reap_order(self):
        marker, cleanup, verifier = self.slow_verifier('emfile')
        processes, events = [], []
        existing_children = self.direct_children()
        real_popen, real_waitpid, real_killpg = subprocess.Popen, os.waitpid, os.killpg
        real_output = M.query_output
        def read_output(process, timeout, **kwargs):
            if not kwargs.get('stop_at_exit'):
                self.wait_for(lambda: marker.exists() and marker.read_text(),
                              'inert child never became ready')
            return real_output(process, timeout, **kwargs)
        capture_error = OSError(errno.EMFILE, 'inert capture fd exhaustion')
        cleanup_error = OSError(errno.EMFILE, 'inert cleanup fd exhaustion')
        def spawn(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            processes.append(process)
            return process
        def waitpid(pid, options):
            result = real_waitpid(pid, options)
            if processes and result[0] == processes[0].pid:
                events.append('reap')
            return result
        def killpg(pid, signum):
            if processes and pid == processes[0].pid:
                events.append(('signal', signum))
                if 'reap' in events:
                    return  # Record the regression without signalling a released PGID.
            return real_killpg(pid, signum)
        try:
            with mock.patch.object(M.subprocess, 'Popen', side_effect=spawn), \
                    mock.patch.object(M, 'query_output', side_effect=read_output), \
                    mock.patch.object(M.selectors, 'DefaultSelector',
                                      side_effect=[capture_error, cleanup_error]), \
                    mock.patch.object(M.os, 'waitpid', side_effect=waitpid), \
                    mock.patch.object(M.os, 'killpg', side_effect=killpg):
                with self.assertRaises(OSError) as raised:
                    M.query([sys.executable, str(verifier)])
            child = int(marker.read_text())
            self.assertEqual((raised.exception is capture_error,
                              not (Path('/proc') / str(child)).exists()), (True, True),
                             'capture error changed or verifier could not reap its separate-session child')
            self.assertTrue(cleanup.exists())
            self.assertIn(('signal', signal.SIGKILL), events)
            self.assertIn('reap', events)
            self.assertLess(max(i for i, event in enumerate(events) if isinstance(event, tuple)),
                            events.index('reap'))
        finally:
            self.cleanup_fixture(processes, existing_children)

    def check_repeated_signal(self, signum, *, startup_delay=0):
        marker, cleanup, verifier = self.slow_verifier(str(signum), startup_delay)
        delivered = []
        readiness_confirmed = False
        existing_children = self.direct_children()
        real_popen, real_output = subprocess.Popen, M.query_output
        def read_output(process, timeout, **kwargs):
            nonlocal readiness_confirmed
            if kwargs.get('stop_at_exit') and readiness_confirmed:
                # Normal capture confirmed readiness. Now start the separate
                # deadline for the verifier's cleanup marker, then inject the
                # real repeated signal before continuing the bounded exit wait.
                self.wait_for(cleanup.exists, 'verifier never began child cleanup')
                os.kill(os.getpid(), signum)
                delivered.append(signum)
            elif not kwargs.get('stop_at_exit'):
                self.wait_for(lambda: marker.exists() and marker.read_text(),
                              'inert child never became ready')
                readiness_confirmed = True
            return real_output(process, timeout, **kwargs)
        def interrupted(sig, frame):
            raise KeyboardInterrupt
        previous = signal.signal(signum, interrupted)
        processes = []
        def spawn(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            processes.append(process)
            return process
        try:
            with mock.patch.object(M.subprocess, 'Popen', side_effect=spawn), \
                    mock.patch.object(M, 'query_output', side_effect=read_output):
                with self.assertRaises(KeyboardInterrupt):
                    M.query([sys.executable, str(verifier)], timeout=.1)
            self.assertEqual(delivered, [signum])
            self.assertIs(signal.getsignal(signum), interrupted)
            child = int(marker.read_text())
            self.assertFalse((Path('/proc') / str(child)).exists(),
                             'second handled signal killed verifier before it reaped its child')
        finally:
            signal.signal(signum, previous)
            self.cleanup_fixture(processes, existing_children)

    def test_missing_readiness_marker_cleans_adopted_child_and_preserves_existing_child(self):
        real_popen, real_wait, real_verifier = subprocess.Popen, self.wait_for, self.slow_verifier
        protected = real_popen([sys.executable, '-c', 'import time; time.sleep(20)'])
        processes, adopted = [], []
        def spawn(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            processes.append(process)
            return process
        def no_marker(name, startup_delay=0):
            return real_verifier(name, startup_delay=20)
        def failed_readiness(predicate, message):
            if message != 'inert child never became ready':
                return real_wait(predicate, message)
            process = processes[-1]
            children = Path('/proc') / str(process.pid) / 'task' / str(process.pid) / 'children'
            real_wait(lambda: children.exists() and children.read_text().strip(),
                      'verifier never spawned the markerless child')
            adopted.extend(int(pid) for pid in children.read_text().split())
            # Simulate failed graceful cleanup after child creation but before
            # readiness. The fixture must find the adopted child without a PID marker.
            os.kill(process.pid, signal.SIGKILL)
            raise AssertionError('inert readiness failure')
        try:
            with mock.patch.object(M.subprocess, 'Popen', side_effect=spawn), \
                    mock.patch.object(self, 'slow_verifier', side_effect=no_marker), \
                    mock.patch.object(self, 'wait_for', side_effect=failed_readiness):
                with self.assertRaisesRegex(AssertionError, 'inert readiness failure'):
                    self.check_repeated_signal(signal.SIGTERM)
            self.assertTrue(adopted)
            self.assertFalse((self.root / ('child-' + str(signal.SIGTERM))).exists())
            for pid in adopted:
                self.assertFalse((Path('/proc') / str(pid)).exists(),
                                 'fixture leaked an adopted child when readiness never appeared')
            self.assertIsNone(protected.poll(), 'fixture cleanup touched an existing child')
        finally:
            for process in processes:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
            for pid in adopted:
                self.cleanup_child(pid)
            if protected.poll() is None:
                protected.kill()
            protected.wait(timeout=5)

    def test_interrupt_after_completed_capture_cleans_group_before_reap(self):
        processes, events, delivered = [], [], []
        existing_children = self.direct_children()
        real_popen, real_output = subprocess.Popen, M.query_output
        real_waitpid, real_killpg = os.waitpid, os.killpg
        def spawn(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            processes.append(process)
            return process
        def read_output(process, timeout, **kwargs):
            output = real_output(process, timeout, **kwargs)
            if not kwargs.get('stop_at_exit'):
                self.assertIsNotNone(os.waitid(os.P_PID, process.pid,
                                              os.WEXITED | os.WNOWAIT | os.WNOHANG))
                self.assertIsNone(process.returncode, 'capture reaped before the completion boundary')
                os.kill(os.getpid(), signal.SIGINT)
                delivered.append(signal.SIGINT)
            return output
        def waitpid(pid, options):
            result = real_waitpid(pid, options)
            if processes and result[0] == processes[0].pid:
                events.append('reap')
            return result
        def killpg(pid, signum):
            if processes and pid == processes[0].pid:
                events.append(('signal', signum))
                if 'reap' in events:
                    return
            return real_killpg(pid, signum)
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        try:
            with mock.patch.object(M.subprocess, 'Popen', side_effect=spawn), \
                    mock.patch.object(M, 'query_output', side_effect=read_output), \
                    mock.patch.object(M.os, 'waitpid', side_effect=waitpid), \
                    mock.patch.object(M.os, 'killpg', side_effect=killpg):
                with self.assertRaises(KeyboardInterrupt):
                    M.query([sys.executable, '-c', 'print("complete")'])
            self.assertEqual(delivered, [signal.SIGINT])
            self.assertIn(('signal', signal.SIGKILL), events,
                          'queued cancellation bypassed process-group cleanup')
            self.assertIn('reap', events)
            self.assertLess(max(i for i, event in enumerate(events) if isinstance(event, tuple)),
                            events.index('reap'))
        finally:
            signal.signal(signal.SIGINT, previous)
            self.cleanup_fixture(processes, existing_children)

    def test_timeout_sends_final_group_signal_before_reaping_leader(self):
        self.check_reap_order(False)

    def test_keyboard_interrupt_never_lets_communicate_reap_before_group_cleanup(self):
        self.check_reap_order(True)

    def check_reap_order(self, interrupt):
        marker = self.root / 'leader-ready'
        descendant_marker = self.root / 'descendant'
        code = ('import os,time; from pathlib import Path\n'
                'child=os.fork()\n'
                'if child == 0:\n'
                ' Path(' + repr(str(descendant_marker)) + ').write_text(str(os.getpid()))\n'
                ' time.sleep(20)\n'
                'else:\n'
                ' Path(' + repr(str(marker)) + ').write_text("ready")\n'
                ' time.sleep(20)\n')
        processes, events = [], []
        existing_children = self.direct_children()
        real_popen, real_waitpid, real_killpg = subprocess.Popen, os.waitpid, os.killpg
        real_output = M.query_output
        def read_output(process, timeout, **kwargs):
            if not kwargs.get('stop_at_exit'):
                self.wait_for(lambda: marker.exists() and descendant_marker.exists()
                              and descendant_marker.read_text(), 'inert group never became ready')
                if interrupt:
                    os.kill(process.pid, signal.SIGTERM)
                    # Keep the exited leader waitable, with its descendant
                    # holding both pipes open, then queue a real SIGINT while
                    # query still owns the process and defers handled signals.
                    self.wait_for(lambda: os.waitid(os.P_PID, process.pid,
                                                   os.WEXITED | os.WNOWAIT | os.WNOHANG),
                                  'leader did not exit')
                    os.kill(os.getpid(), signal.SIGINT)
            return real_output(process, timeout, **kwargs)
        def spawn(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            processes.append(process)
            return process
        def waitpid(pid, options):
            result = real_waitpid(pid, options)
            if processes and result[0] == processes[0].pid:
                events.append('reap')
            return result
        def killpg(pid, signum):
            if processes and pid == processes[0].pid:
                events.append(('signal', signum))
                if 'reap' in events:
                    return  # Record the regression without signalling a released PGID.
            return real_killpg(pid, signum)
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        try:
            with mock.patch.object(M.subprocess, 'Popen', side_effect=spawn), \
                    mock.patch.object(M, 'query_output', side_effect=read_output), \
                    mock.patch.object(M.os, 'waitpid', side_effect=waitpid), \
                    mock.patch.object(M.os, 'killpg', side_effect=killpg):
                with self.assertRaises(KeyboardInterrupt if interrupt else subprocess.TimeoutExpired):
                    M.query([sys.executable, '-c', code], timeout=2 if interrupt else .1)
            self.assertIn(('signal', signal.SIGKILL), events)
            self.assertIn('reap', events)
            self.assertLess(max(i for i, event in enumerate(events) if isinstance(event, tuple)),
                            events.index('reap'),
                            'numeric process group was signalled after its leader was reaped: ' + repr(events))
            self.assertTrue(processes[0].stdout.closed)
            self.assertTrue(processes[0].stderr.closed)
        finally:
            signal.signal(signal.SIGINT, previous)
            self.cleanup_fixture(processes, existing_children)


if __name__ == '__main__':
    unittest.main()
