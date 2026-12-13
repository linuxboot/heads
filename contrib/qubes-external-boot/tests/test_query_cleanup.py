"""Real inert-process regressions for the controller's cancellation lifecycle."""
from contextlib import ExitStack
import errno
import fcntl
import importlib.util
import os
from pathlib import Path
import signal
import shlex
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


if __package__:
    from .fork_fixture import SubreaperTestCase, child_exited, watch_process
else:
    from fork_fixture import SubreaperTestCase, child_exited, watch_process


class QueryCleanupTests(SubreaperTestCase):
    def set_up_subreaper(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='exitrd-query-inert-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def wait_for(self, predicate, message):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(.005)
        self.fail(message)

    def record_group_signals(self, processes, events):
        real_killpg = os.killpg
        def killpg(pid, signum):
            self.assertTrue(processes and pid == processes[0].pid, 'unexpected process group')
            try:
                os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            except ChildProcessError:
                self.fail('group signal attempted after its leader was reaped')
            events.append(('signal', signum))
            return real_killpg(pid, signum)
        return killpg

    def cleanup_fixture(self, processes, existing_children):
        try:
            for process in processes:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)
        finally:
            # A nested fixture can have an intentionally protected child.
            # The worker's final teardown drains all generations to ECHILD.
            self.cleanup_descendants(preserve=existing_children)

    def test_cleanup_child_does_not_signal_exited_or_reaped_children(self):
        for already_reaped in (False, True):
            with self.subTest(already_reaped=already_reaped):
                process = subprocess.Popen([sys.executable, '-c', 'pass'])
                try:
                    self.wait_for(lambda: os.waitid(os.P_PID, process.pid,
                                                   os.WEXITED | os.WNOWAIT | os.WNOHANG),
                                  'inert process did not exit before cleanup')
                    if already_reaped:
                        process.wait(timeout=5)
                    with mock.patch.object(os, 'kill',
                                           side_effect=AssertionError('signal after child exit')):
                        self.cleanup_child(process.pid)
                    with self.assertRaises(ChildProcessError):
                        os.waitpid(process.pid, os.WNOHANG)
                finally:
                    if process.poll() is None:
                        process.kill()
                    process.wait(timeout=5)

    def test_success_drains_large_stdout_and_stderr_without_deadlock(self):
        code = ('import os; '
                'os.write(1, b"  " + b"x" * 131072); '
                'os.write(2, b"y" * 131072); os.write(1, b"  ")')
        self.assertEqual(M.query([sys.executable, '-c', code], timeout=5), 'x' * 131072)

    def test_descendant_cleanup_signals_siblings_before_waiting_for_one(self):
        children = [subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'])
                    for _ in range(2)]
        pids = {child.pid for child in children}
        sent = set()
        real_kill = os.kill
        def delay_until_both_signalled(pid, signum):
            self.assertIn(pid, pids)
            self.assertEqual(signum, signal.SIGKILL)
            if pid in sent:
                return
            sent.add(pid)
            if sent == pids:
                for child in children:
                    real_kill(child.pid, signal.SIGKILL)
        try:
            with mock.patch.object(os, 'kill', side_effect=delay_until_both_signalled):
                self.cleanup_descendants()
            self.assertEqual(sent, pids)
            for child in children:
                with self.assertRaises(ChildProcessError):
                    os.waitpid(child.pid, os.WNOHANG)
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=5)

    def test_nonzero_exit_remains_check_failure_without_group_signals(self):
        with mock.patch.object(M.os, 'killpg', wraps=os.killpg) as killpg:
            with self.assertRaises(M.IntegrationError) as raised:
                M.query([sys.executable, '-c', 'import sys; print("ignored"); sys.exit(7)'])
        self.assertIn('(exit 7)', str(raised.exception))
        killpg.assert_not_called()

    def test_supervised_verifier_terminates_reader_and_file_holding_grandchild(self):
        for outcome in ('stopped', 'success', 'nonzero'):
            with self.subTest(outcome=outcome):
                self.check_supervised_group(outcome)

    def check_supervised_group(self, outcome):
        image = self.root / ('candidate-' + outcome)
        image.write_bytes(b'INERT CANDIDATE')
        marker = self.root / ('grandchild-' + outcome)
        reader_marker = self.root / ('reader-' + outcome)
        verifier = self.root / ('supervised-' + outcome + '.py')
        grandchild = ('import os,time; from pathlib import Path; '
                      'image=open(' + repr(str(image)) + ',"rb"); '
                      'Path(' + repr(str(marker)) + ').write_text(str(os.getpid())); time.sleep(20)')
        reader = ('import os,subprocess,sys,time; from pathlib import Path; '
                  'image=open(' + repr(str(image)) + ',"rb"); '
                  'subprocess.Popen([sys.executable,"-B","-c",' + repr(grandchild) + '],'
                  'stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL); '
                  'Path(' + repr(str(reader_marker)) + ').write_text(str(os.getpid())); ' +
                  ('time.sleep(20)' if outcome == 'stopped' else
                   'sys.exit(' + ('7' if outcome == 'nonzero' else '0') + ')'))
        verifier.write_text(
            'import importlib.util,sys\nsys.dont_write_bytecode=True\n'
            's=importlib.util.spec_from_file_location("v", ' + repr(str(BASE / 'exitrd/candidate-verify.py')) + ')\n'
            'v=importlib.util.module_from_spec(s); s.loader.exec_module(v)\n'
            'def verify(*a, **kw):\n'
            ' v.bounded_command([sys.executable,"-B","-c",' + repr(reader) + '],64,**kw)\n'
            ' return {}\n'
            'v.verify_candidate=verify\n'
            'sys.exit(v.main(["--image","inert","--kernel","inert","--supervised"]))\n')
        processes, readers, events = [], {}, []
        watches = ExitStack()
        existing_children = self.direct_children()
        real_popen, real_output = subprocess.Popen, M.query_output
        real_waitpid = os.waitpid
        def spawn(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            processes.append(process)
            return process
        def capture(process, timeout, **kwargs):
            if not kwargs.get('stop_at_exit'):
                self.wait_for(lambda: marker.exists() and marker.read_text() and
                              reader_marker.exists() and reader_marker.read_text(), 'reader family not ready')
                child = int(marker.read_text())
                readers[child] = watches.enter_context(watch_process(child))
                self.assertEqual(os.getpgid(child), process.pid)
                if outcome == 'stopped':
                    reader_pid = int(reader_marker.read_text())
                    readers[reader_pid] = watches.enter_context(watch_process(reader_pid))
                    os.kill(process.pid, signal.SIGSTOP)
                    timeout = .05
            else:
                # Exercise the actual forced fallback without a ten-second test.
                kwargs['deadline'] = time.monotonic() + .1
            return real_output(process, timeout, **kwargs)
        def waitpid(pid, options):
            result = real_waitpid(pid, options)
            if processes and result[0] == processes[0].pid:
                events.append('reap')
            return result
        try:
            with mock.patch.object(M.subprocess, 'Popen', side_effect=spawn), \
                    mock.patch.object(M, 'query_output', side_effect=capture), \
                    mock.patch.object(M.os, 'killpg', side_effect=self.record_group_signals(processes, events)), \
                    mock.patch.object(M.os, 'waitpid', side_effect=waitpid):
                command = [sys.executable, '-B', str(verifier)]
                if outcome == 'success':
                    self.assertEqual(M.query(command, supervised=True), '{}')
                else:
                    error = subprocess.TimeoutExpired if outcome == 'stopped' else M.IntegrationError
                    with self.assertRaises(error):
                        M.query(command, supervised=True)
            self.assertIn(('signal', signal.SIGKILL), events)
            self.assertIsNotNone(processes[0].returncode)
            self.assertLess(max(i for i, event in enumerate(events) if isinstance(event, tuple)),
                            events.index('reap'))
            for child, exited in readers.items():
                self.assertTrue(exited(5), 'reader family survived the final group signal')
                # Adopted zombies no longer retain the candidate fd.
                self.assertEqual(list((Path('/proc') / str(child) / 'fd').glob('*')), [])
        finally:
            watches.close()
            self.cleanup_fixture(processes, existing_children)

    def test_header_writer_keeps_inherited_lock_after_controller_is_killed(self):
        lock = self.root / 'maintenance.lock'
        marker = self.root / 'header-writer'
        release = self.root / 'release-header'
        controller = self.root / 'controller.py'
        writer = ('import os,time; from pathlib import Path\n'
                  f'marker = Path({str(marker)!r})\n'
                  'temporary = marker.with_suffix(".tmp")\n'
                  'temporary.write_text(str(os.getpid()))\n'
                  'temporary.replace(marker)\n'
                  'deadline = time.monotonic() + 20\n'
                  f'while not Path({str(release)!r}).exists():\n'
                  ' if time.monotonic() >= deadline: raise SystemExit("header fixture release timed out")\n'
                  ' time.sleep(.01)\n')
        controller.write_text(
            'import fcntl,importlib.util,os,sys\nsys.dont_write_bytecode=True\n'
            's=importlib.util.spec_from_file_location("m",' + repr(str(BASE / 'integrate.py')) + ')\n'
            'm=importlib.util.module_from_spec(s); s.loader.exec_module(m)\n'
            'fd=os.open(' + repr(str(lock)) + ',os.O_RDWR|os.O_CREAT,0o600)\n'
            'fcntl.flock(fd,fcntl.LOCK_EX)\n'
            # Bash starts the writer by normal exec inheritance, as HEADER_VERIFY does.
            'm.query(["/bin/bash","-c",' + repr('"$1" -B -c "$2"; :') + ',"header",'
            'sys.executable,' + repr(writer) + '],maintenance_lock_fd=fd)\n')
        existing_children = self.direct_children()
        process = subprocess.Popen([sys.executable, '-B', str(controller)], start_new_session=True,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            self.wait_for(marker.exists, 'header writer not ready')
            process.kill()
            process.wait(timeout=5)
            writer_pid = int(marker.read_text())
            writer_fds = (Path('/proc') / str(writer_pid) / 'fd').iterdir()
            self.assertTrue(any(fd.samefile(lock) for fd in writer_fds),
                            'the writer itself must retain an open descriptor for the lock')
            with lock.open('rb') as stream:
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                release.touch()
                def unlocked():
                    try:
                        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        return True
                    except BlockingIOError:
                        return False
                self.wait_for(unlocked, 'header writer did not release inherited lock')
        finally:
            release.touch()
            self.cleanup_fixture([process], existing_children)
            process.stderr.close()

    def test_payload_reader_family_holds_lock_after_controller_and_verifier_die(self):
        image = self.root / 'prova-test.img'
        # The real verifier checks the archive before starting the reader.
        tree = self.root / 'archive'
        for name in ('luks/header.img', 'etc/crypttab', 'usr/lib/dracut/modules.txt',
                     'usr/lib/v56-exitrd/payload.cpio', 'usr/lib/v56-exitrd/metadata.json',
                     'usr/lib/v56-exitrd/payload.sha256', 'var/lib/dracut/hooks/pre-pivot/98-stage-exitrd.sh'):
            path = tree / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'inert fixture')
        names = [str(path.relative_to(tree)) for path in sorted(tree.rglob('*'))]
        with image.open('wb') as out:
            subprocess.run(['cpio', '--quiet', '-o', '-H', 'newc'], cwd=tree,
                           input=('\n'.join(names) + '\n').encode(), stdout=out, check=True)
        lock = self.root / 'maintenance.lock'
        marker, release = self.root / 'family-ready', self.root / 'release-family'
        leaf = self.root / 'leaf.py'
        leaf.write_text('import os,sys,time\nfrom pathlib import Path\n'
                        'ready,release = map(Path, sys.argv[1:])\n'
                        'tmp = ready.with_suffix(".tmp")\n'
                        'tmp.write_text(f"{os.getsid(0)} {os.getppid()} {os.getpid()}")\n'
                        'tmp.replace(ready)\ndeadline=time.monotonic()+20\n'
                        'while not release.exists() and time.monotonic()<deadline: time.sleep(.01)\n')
        reader = self.root / 'lsinitrd'
        reader.write_text('#!/bin/sh\n' + shlex.join([sys.executable, '-B', str(leaf), str(marker), str(release)]) +
                          ' &\nwait\n')
        reader.chmod(0o700)
        # Exercise the real controller, verifier entry point, extraction and
        # shell exec inheritance. Only the V56 filesystem prerequisites are inert.
        (self.root / 'candidate-verify.py').write_text(
            'import importlib.util,sys\nfrom pathlib import Path\nsys.dont_write_bytecode=True\n'
            f's=importlib.util.spec_from_file_location("v", {str(BASE / "exitrd/candidate-verify.py")!r})\n'
            'v=importlib.util.module_from_spec(s); s.loader.exec_module(v)\n'
            f'v.LSINITRD=Path({str(reader)!r}); v.MAINTENANCE_LOCK=Path({str(lock)!r})\n'
            'v.check_swap=lambda:None; v.guard_candidate=lambda p,k:p.stat()\n'
            'v.trusted_file=lambda *a,**kw:b""; v.load_builder=lambda data:None\nsys.exit(v.main())\n')
        controller = self.root / 'controller.py'
        controller.write_text(
            'import fcntl,importlib.util,os,sys\nfrom pathlib import Path\nsys.dont_write_bytecode=True\n'
            f's=importlib.util.spec_from_file_location("m", {str(BASE / "integrate.py")!r})\n'
            'm=importlib.util.module_from_spec(s); s.loader.exec_module(m)\n'
            f'fd=os.open({str(lock)!r},os.O_RDWR|os.O_CREAT,0o600); fcntl.flock(fd,fcntl.LOCK_EX)\n'
            f'm.LIB=Path({str(self.root)!r}); m.HEADER_VERIFY=":"\n'
            'from contextlib import nullcontext\n'
            'm.check_components=lambda:None; m.maintenance_guard=lambda k,check_signals=None:None\n'
            'm.checked_image_hash=lambda p,k:nullcontext("a"*64)\n'
            'real_query = m.query\n'
            'def fixture_query(argv, **kwargs):\n'
            ' if argv[1:3] == ["-I", str(m.LIB / "candidate-verify.py")]:\n'
            '  argv = [sys.executable, *argv[1:]]\n'
            ' return real_query(argv, **kwargs)\n'
            'm.query = fixture_query\n'
            f'm.check_candidate("test",Path({str(image)!r}),fd)\n')
        existing_children = self.direct_children()
        process = subprocess.Popen([sys.executable, '-B', str(controller)], start_new_session=True,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            self.wait_for(marker.exists, 'member reader family did not start')
            verifier, reader_pid, child = map(int, marker.read_text().split())
            process.kill()
            process.wait(timeout=5)
            with lock.open('rb') as contender:
                for pid in (verifier, reader_pid, child):
                    # Observe the actual fd in each survivor before terminating
                    # its parent generation. Only the independent contender remains at the end.
                    with self.subTest(holder=pid):
                        self.assertTrue(any(f.samefile(lock) for f in (Path('/proc') / str(pid) / 'fd').iterdir()))
                        with self.assertRaises(BlockingIOError):
                            fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    with watch_process(pid) as exited:
                        if pid == child:
                            release.touch()
                        else:
                            # The previous generation is dead. Only signal its adopted child,
                            # whose PID this single-threaded subreaper keeps until the final reap.
                            self.assertFalse(child_exited(pid), 'holder is not a live child of this test')
                            self.assertFalse(exited(), 'original holder exited before the signal')
                            os.kill(pid, signal.SIGKILL)
                        self.assertTrue(exited(5), 'fixture did not exit')
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            release.touch()
            self.cleanup_fixture([process], existing_children)
            process.stderr.close()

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
        previous_trace = sys.gettrace()
        try:
            with mock.patch.object(M.subprocess, 'Popen', side_effect=spawn):
                try:
                    sys.settrace(at_cleanup_entry)
                    with self.assertRaises(KeyboardInterrupt):
                        M.query([sys.executable, '-c', 'import time; time.sleep(20)'], timeout=.1)
                finally:
                    sys.settrace(previous_trace)
            self.assertEqual(delivered, [signal.SIGTERM])
            self.assertIsNotNone(processes[0].returncode,
                                 'query did not reap the child after cleanup')
        finally:
            sys.settrace(previous_trace)
            signal.signal(signal.SIGTERM, previous)
            for process in processes:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)

    def test_repeated_handled_signals_allow_separate_session_cleanup(self):
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=signum):
                self.check_signal_during_cleanup(signum)

    def test_cleanup_signal_deadline_starts_after_delayed_child_readiness(self):
        # Advancing past a whole grace period during capture must still leave
        # a cleanup budget when the child actually becomes ready.
        real_wait = self.wait_for
        offset = 0
        def wait_and_advance(predicate, message):
            nonlocal offset
            real_wait(predicate, message)
            if message == 'inert child never became ready':
                offset += 60
        clock = mock.Mock(wraps=time)
        now = time.monotonic
        clock.monotonic.side_effect = lambda: now() + offset
        with mock.patch.object(M, 'time', clock), \
                mock.patch.object(self, 'wait_for', side_effect=wait_and_advance):
            budgets = self.check_signal_during_cleanup(signal.SIGTERM, timeout_first=True)
        self.assertEqual(offset, 60)
        self.assertEqual(len(budgets), 1)
        self.assertGreater(budgets[0], 0, 'capture delay consumed the cleanup grace')
        self.assertLessEqual(budgets[0], 10)

    def test_pause_at_cleanup_reader_or_fallback_entry_does_not_restart_budget(self):
        real_read = M.query_output
        real_wait = M.wait_for_exit
        for fallback in (False, True):
            with self.subTest(fallback=fallback):
                clock = mock.Mock(wraps=time)
                clock.monotonic.return_value = 100
                # Both pipes are closed, so a live leader sleeps if the reader
                # or waitid fallback accidentally grants a fresh wait period.
                clock.sleep.side_effect = subprocess.TimeoutExpired('inert', 10)
                capture_error = RuntimeError('inert capture failure')
                processes = []
                existing_children = self.direct_children()
                def read(process, timeout, **kwargs):
                    if not kwargs.get('stop_at_exit'):
                        processes.append(process)
                        os.kill(process.pid, signal.SIGSTOP)
                        self.wait_for(lambda: os.waitid(os.P_PID, process.pid, os.WSTOPPED | os.WNOHANG),
                                      'inert leader did not stop')
                        process.stdout.close()
                        process.stderr.close()
                        raise capture_error
                    if fallback:
                        raise OSError(errno.EMFILE, 'inert selector exhaustion')
                    clock.monotonic.return_value += 11  # after handoff to the reader
                    return real_read(process, timeout, **kwargs)
                def wait(process, timeout, **kwargs):
                    clock.monotonic.return_value += 11  # after handoff to the fallback
                    return real_wait(process, timeout, **kwargs)
                try:
                    with mock.patch.object(M, 'time', clock), mock.patch.object(M, 'query_output', read), \
                            mock.patch.object(M, 'wait_for_exit', wait), self.assertRaises(RuntimeError) as error:
                        M.query([sys.executable, '-c', 'import time; time.sleep(20)'])
                    self.assertIs(error.exception, capture_error)
                    self.assertEqual(processes[0].returncode, -signal.SIGKILL)
                    clock.sleep.assert_not_called()
                finally:
                    self.cleanup_fixture(processes, existing_children)

    def slow_verifier(self, name, startup_delay=0):
        marker = self.root / ('child-' + name)
        cleanup = self.root / ('cleanup-' + name)
        release = self.root / ('release-' + name)
        verifier = self.root / ('verifier-' + name + '.py')
        child_code = ('import os,time; from pathlib import Path; '
                      'time.sleep(' + repr(startup_delay) + '); '
                      'Path(' + repr(str(marker)) + ').write_text(str(os.getpid())); time.sleep(20)')
        verifier.write_text(
            'import importlib.util,sys,time\nsys.dont_write_bytecode=True\nfrom pathlib import Path\n'
            's=importlib.util.spec_from_file_location("v", ' + repr(str(BASE / 'exitrd/candidate-verify.py')) + ')\n'
            'v=importlib.util.module_from_spec(s); s.loader.exec_module(v)\n'
            'real_killpg=v.os.killpg\n'
            'def slow_cleanup(pid, signum):\n'
            ' Path(' + repr(str(cleanup)) + ').write_text("ready")\n'
            ' deadline=time.monotonic()+8\n'
            ' while not Path(' + repr(str(release)) + ').exists():\n'
            '  if time.monotonic() >= deadline: raise TimeoutError("fixture cleanup release missing")\n'
            '  time.sleep(.005)\n'
            ' Path(' + repr(str(cleanup)) + ').write_text("released")\n'
            ' return real_killpg(pid, signum)\n'
            'v.os.killpg=slow_cleanup\n'
            'v.verify_candidate=lambda *a: v.bounded_command([sys.executable,"-c",' + repr(child_code) + '],64)\n'
            'sys.exit(v.main(["--image","inert","--kernel","inert"]))\n')
        return marker, cleanup, release, verifier

    def test_selector_failure_preserves_grace_original_error_and_reap_order(self):
        marker, cleanup, release, verifier = self.slow_verifier('emfile')
        processes, events = [], []
        existing_children = self.direct_children()
        real_popen, real_waitpid = subprocess.Popen, os.waitpid
        clock = mock.Mock(wraps=time)
        clock.monotonic.return_value = 100
        budgets = []
        real_output = M.query_output
        def read_output(process, timeout, **kwargs):
            if not kwargs.get('stop_at_exit'):
                self.wait_for(lambda: marker.exists() and marker.read_text(),
                              'inert child never became ready')
                clock.monotonic.return_value += 60
            else:
                # Three seconds of grace elapse before the cleanup selector fails.
                clock.monotonic.return_value += 3
            return real_output(process, timeout, **kwargs)
        real_wait_for_exit = M.wait_for_exit
        def wait_for_exit(process, timeout, *, deadline):
            # Release the synthetic verifier only once query reaches the grace
            # wait following the second selector failure.
            try:
                self.wait_for(cleanup.exists, 'verifier never began child cleanup')
            finally:
                release.touch()
            remaining = deadline - clock.monotonic()
            budgets.append(remaining)
            with mock.patch.object(M, 'time', time):
                return real_wait_for_exit(process, remaining)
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
        try:
            with mock.patch.object(M, 'time', clock), \
                    mock.patch.object(M.subprocess, 'Popen', side_effect=spawn), \
                    mock.patch.object(M, 'query_output', side_effect=read_output), \
                    mock.patch.object(M, 'wait_for_exit', side_effect=wait_for_exit), \
                    mock.patch.object(M.selectors, 'DefaultSelector',
                                      side_effect=[capture_error, cleanup_error]), \
                    mock.patch.object(M.os, 'waitpid', side_effect=waitpid), \
                    mock.patch.object(M.os, 'killpg', side_effect=self.record_group_signals(processes, events)):
                with self.assertRaises(OSError) as raised:
                    M.query([sys.executable, str(verifier)])
            self.assertEqual(budgets, [7], 'fallback did not retain the remaining cleanup grace')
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
            release.touch()
            self.cleanup_fixture(processes, existing_children)

    def check_signal_during_cleanup(self, signum, *, timeout_first=False):
        marker, cleanup, release, verifier = self.slow_verifier(str(signum))
        handled, cleanup_causes, cleanup_budgets = [], [], []
        readiness_confirmed = False
        existing_children = self.direct_children()
        real_popen, real_output = subprocess.Popen, M.query_output
        def read_output(process, timeout, **kwargs):
            nonlocal readiness_confirmed
            if kwargs.get('stop_at_exit'):
                cleanup_causes.append(type(sys.exc_info()[1]))
                cleanup_budgets.append(kwargs['deadline'] - M.time.monotonic())
                try:
                    if readiness_confirmed:
                        self.wait_for(cleanup.exists, 'verifier never began child cleanup')
                        # The verifier cannot kill/reap its worker until release.
                        self.assertIsNone(os.waitid(os.P_PID, process.pid,
                                                    os.WEXITED | os.WNOHANG | os.WNOWAIT))
                        os.kill(os.getpid(), signum)
                finally:
                    release.touch()
            else:
                self.wait_for(lambda: marker.exists() and marker.read_text(),
                              'inert child never became ready')
                readiness_confirmed = True
                if not timeout_first:
                    os.kill(os.getpid(), signum)
            return real_output(process, timeout, **kwargs)
        def interrupted(sig, frame):
            handled.append(sig)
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
            self.assertEqual(cleanup_causes, [subprocess.TimeoutExpired if timeout_first else KeyboardInterrupt])
            self.assertEqual(handled, [signum] if timeout_first else [signum, signum])
            self.assertEqual(cleanup.read_text(), 'released', 'verifier did not observe the release')
            self.assertIs(signal.getsignal(signum), interrupted)
            child = int(marker.read_text())
            self.assertFalse((Path('/proc') / str(child)).exists(),
                             'second handled signal killed verifier before it reaped its child')
        finally:
            release.touch()
            signal.signal(signum, previous)
            self.cleanup_fixture(processes, existing_children)
        return cleanup_budgets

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
                    self.check_signal_during_cleanup(signal.SIGTERM)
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
        real_waitpid = os.waitpid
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
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        try:
            with mock.patch.object(M.subprocess, 'Popen', side_effect=spawn), \
                    mock.patch.object(M, 'query_output', side_effect=read_output), \
                    mock.patch.object(M.os, 'waitpid', side_effect=waitpid), \
                    mock.patch.object(M.os, 'killpg', side_effect=self.record_group_signals(processes, events)):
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
        code = ('import os,signal,time; from pathlib import Path\n'
                'child=os.fork()\n'
                'if child == 0:\n'
                ' signal.signal(signal.SIGTERM, signal.SIG_IGN)\n'
                ' Path(' + repr(str(descendant_marker)) + ').write_text(str(os.getpid()))\n'
                ' time.sleep(20)\n'
                'else:\n'
                ' Path(' + repr(str(marker)) + ').write_text("ready")\n'
                ' time.sleep(20)\n')
        processes, events = [], []
        existing_children = self.direct_children()
        real_popen, real_waitpid = subprocess.Popen, os.waitpid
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
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        try:
            with mock.patch.object(M.subprocess, 'Popen', side_effect=spawn), \
                    mock.patch.object(M, 'query_output', side_effect=read_output), \
                    mock.patch.object(M.os, 'waitpid', side_effect=waitpid), \
                    mock.patch.object(M.os, 'killpg', side_effect=self.record_group_signals(processes, events)):
                with self.assertRaises(KeyboardInterrupt if interrupt else subprocess.TimeoutExpired):
                    M.query([sys.executable, '-c', code], timeout=2 if interrupt else .1)
            self.assertIn(('signal', signal.SIGKILL), events)
            self.assertIn('reap', events)
            self.assertLess(max(i for i, event in enumerate(events) if isinstance(event, tuple)),
                            events.index('reap'),
                            'numeric process group was signalled after its leader was reaped: ' + repr(events))
            self.assertTrue(processes[0].stdout.closed)
            self.assertTrue(processes[0].stderr.closed)
            descendant = int(descendant_marker.read_text())
            self.wait_for(lambda: os.waitid(os.P_PID, descendant,
                                           os.WEXITED | os.WNOWAIT | os.WNOHANG),
                          'query cleanup left its TERM-ignoring descendant alive')
            exited = os.waitid(os.P_PID, descendant, os.WEXITED | os.WNOWAIT | os.WNOHANG)
            self.assertEqual((exited.si_code, exited.si_status), (os.CLD_KILLED, signal.SIGKILL))
        finally:
            signal.signal(signal.SIGINT, previous)
            self.cleanup_fixture(processes, existing_children)


if __name__ == '__main__':
    unittest.main()
