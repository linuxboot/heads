"""Linux test fixtures for inode attributes and isolated child processes."""
from contextlib import contextmanager
import ctypes
import errno
import fcntl
import importlib
from pathlib import Path
import os
import select
import selectors
import signal
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock


_PIDFD_UNAVAILABLE = (errno.ENOSYS, errno.EPERM, errno.EACCES)


@contextmanager
def optional_pidfd(pid):
    fd = None
    opener = getattr(os, 'pidfd_open', None)
    if opener is not None:
        try:
            fd = opener(pid)
        except OSError as error:
            if error.errno not in _PIDFD_UNAVAILABLE:
                raise
    try:
        yield fd
    finally:
        if fd is not None:
            os.close(fd)


def child_exited(pid):
    """Leave the single-threaded caller's child waitable and its PID reserved."""
    return os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is not None


def wait_for_worker(pid, cancel_fd, timeout):
    with optional_pidfd(pid) as fd:
        if fd is not None:
            ready, _, _ = select.select([fd, cancel_fd], [], [], timeout)
            if fd in ready:
                return 'exit'
            return 'cancel' if ready else 'timeout'

        deadline = time.monotonic() + timeout
        while not child_exited(pid):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return 'timeout'
            if select.select([cancel_fd], [], [], min(.025, remaining))[0]:
                return 'exit' if child_exited(pid) else 'cancel'
        return 'exit'


def _wait_until(observed, timeout):
    deadline = time.monotonic() + timeout
    while not observed():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(.01, remaining))
    return True


@contextmanager
def watch_process(pid, *, reaped=False):
    """Open while the fixture holds its target alive. Never reopen a numeric PID."""
    with optional_pidfd(pid) as fd:
        if fd is not None:
            if not reaped:
                with selectors.PollSelector() as poll:
                    poll.register(fd, selectors.EVENT_READ)
                    yield lambda timeout=0: bool(poll.select(timeout))
                return
            send = getattr(signal, 'pidfd_send_signal', None)
            if send is not None:
                def collected():
                    try:
                        send(fd, 0)  # Signal 0 still finds a zombie.
                    except ProcessLookupError:
                        return True
                    return False
                try:
                    collected()  # Check that this operation is permitted while the target is held.
                except OSError as error:
                    if error.errno not in _PIDFD_UNAVAILABLE:
                        raise
                else:
                    yield lambda timeout=0: _wait_until(collected, timeout)
                    return

        with open(f'/proc/{pid}/stat', 'rb', buffering=0) as stat_file:
            def observed():
                try:
                    stat = os.pread(stat_file.fileno(), 8192, 0)
                except ProcessLookupError:
                    return True  # The original task was reaped, even if the PID has been reused.
                # The command in parentheses can itself contain spaces and closing parentheses.
                state = stat.rsplit(b') ', 1)[1].split(None, 1)[0]
                return not reaped and state in (b'Z', b'X')
            yield lambda timeout=0: _wait_until(observed, timeout)


@contextmanager
def fixture_inode_flags(root, protected=None, flags=0):
    """Model GETFLAGS on this fixture filesystem, optionally protecting one inode."""
    root = root.resolve()
    selected = protected.stat() if protected is not None else None
    real_ioctl = fcntl.ioctl
    getflags = 0x80086601 if struct.calcsize('l') == 8 else 0x80046601
    def ioctl(fd, request, *args):
        if request == getflags and Path(os.readlink(f'/proc/self/fd/{fd}')).is_relative_to(root):
            value = flags if selected is not None and os.path.samestat(os.fstat(fd), selected) else 0
            if isinstance(value, OSError):
                raise value
            return struct.pack('=I', value) + bytes(len(args[0]) - 4)
        return real_ioctl(fd, request, *args)
    with mock.patch.object(fcntl, 'ioctl', new=ioctl):
        yield


def _wait(pid, timeout, interrupts=()):
    deadline = time.monotonic() + timeout
    while True:
        if interrupts:
            pending = signal.sigtimedwait(interrupts, 0)
            if pending is not None:
                signum = pending.si_signo
                handler = signal.getsignal(signum)
                if handler == signal.SIG_DFL:
                    # Restore the actual terminating signal after child cleanup.
                    signal.raise_signal(signum)
                    raise SystemExit(128 + signum)
                handler(signum, sys._getframe())
        waited, status = os.waitpid(pid, os.WNOHANG)
        if waited:
            return status
        if time.monotonic() >= deadline:
            return None
        time.sleep(.01)


def wait_for_crash(action, boundary):
    child_handler = signal.getsignal(signal.SIGCHLD)
    handled = {s for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
               if signal.getsignal(s) == signal.SIG_DFL or callable(signal.getsignal(s))}
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, handled)
    try:
        if child_handler == signal.SIG_IGN:
            signal.signal(signal.SIGCHLD, signal.SIG_DFL)
        pid = os.fork()
        if pid == 0:
            try:
                if child_handler == signal.SIG_IGN:
                    signal.signal(signal.SIGCHLD, child_handler)
                signal.pthread_sigmask(signal.SIG_SETMASK, previous)
                action()
            finally:
                os._exit(99)
        try:
            # Dispatch only during the owned wait, respecting already-blocked signals.
            status = _wait(pid, 10, handled - previous)
            if status is None:
                raise AssertionError(f'child did not reach {boundary} before deadline')
        except BaseException:
            try:
                waited, _ = os.waitpid(pid, os.WNOHANG)
            except ChildProcessError:
                waited = pid
            if not waited:
                os.kill(pid, signal.SIGKILL)
                if _wait(pid, 5) is None:
                    raise AssertionError(f'child could not be reaped after {boundary}')
            raise
    except BaseException as first:
        # A second Ctrl-C can be delivered while unmasking after cleanup. Keep
        # the exception which actually interrupted the wait (or failed cleanup).
        try:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous)
        finally:
            raise first
    finally:
        if child_handler == signal.SIG_IGN:
            signal.signal(signal.SIGCHLD, child_handler)
    signal.pthread_sigmask(signal.SIG_SETMASK, previous)
    return status


@contextmanager
def owned_session(command, cleanup, **kwargs):
    # Delay Ctrl-C during spawn and cleanup. A signal in the body can unwind
    # immediately, but a second one must not interrupt the group's final reap.
    previous = signal.getsignal(signal.SIGINT)
    pending = False
    in_body = False
    interrupted = False
    proc = None

    def interrupt(signum, frame):
        nonlocal pending, in_body
        if in_body:
            in_body = False
            previous(signum, frame)
            in_body = True  # A custom handler can return.
        else:
            pending = True

    try:
        if callable(previous):
            signal.signal(signal.SIGINT, interrupt)
        proc = subprocess.Popen(command, start_new_session=True, **kwargs)
        try:
            in_body = True
            if pending:
                pending = False
                signal.raise_signal(signal.SIGINT)
            yield proc
        finally:
            in_body = False
    except KeyboardInterrupt:
        interrupted = True
        raise
    finally:
        try:
            if proc is not None:
                cleanup(proc)
        finally:
            if callable(previous):
                try:
                    signal.signal(signal.SIGINT, previous)
                    if pending and not interrupted:
                        signal.raise_signal(signal.SIGINT)
                except KeyboardInterrupt:
                    # The first interrupt is already unwinding through this finally.
                    if not interrupted:
                        raise


def finish_guardian(guardian, grace=15):
    guardian.stdin.close()
    try:
        guardian.wait(timeout=grace)
        return
    except subprocess.TimeoutExpired:
        guardian.send_signal(signal.SIGCONT)
    try:
        guardian.wait(timeout=grace)
        return
    except subprocess.TimeoutExpired:
        pass

    # Even if the normal wait is stuck, the dedicated guardian can reap its
    # whole tree, including descendants in separate sessions, before it exits.
    guardian.send_signal(signal.SIGUSR1)
    guardian.send_signal(signal.SIGCONT)
    guardian.wait(timeout=15)


class SubreaperTestCase(unittest.TestCase):
    """Run each process-tree test in a fresh interpreter, apart from runner helpers."""
    _in_subreaper = False

    def setUp(self):
        if self._in_subreaper:
            self.set_up_subreaper()

    @classmethod
    def require_proc_children(cls):
        # A subreaper can be enabled even on kernels without CONFIG_PROC_CHILDREN.
        # Its guardian needs this list to reclaim detached descendants.
        try:
            cls.direct_children()
        except (FileNotFoundError, PermissionError) as error:
            raise unittest.SkipTest(f'process-tree tests require a readable procfs child list: {error}') from error

    def _callTestMethod(self, method):
        if self._in_subreaper:
            return super()._callTestMethod(method)
        self.require_proc_children()
        module = Path(sys.modules[type(self).__module__].__file__).stem
        command = [sys.executable, '-B', __file__, module, type(self).__name__, method.__name__]
        # Discovery's sys.path is local to the runner. The guardian, worker and
        # nested interpreters need the same test directory with PYTHONSAFEPATH.
        test_dir = str(Path(__file__).resolve().parent)
        env = os.environ.copy()
        env['PYTHONPATH'] = os.pathsep.join(filter(None, (test_dir, env.get('PYTHONPATH'))))
        # Only the guardian reads this pipe. Closing it hands cancellation to
        # a process outside the test, even when the worker or a fixture stalls.
        with tempfile.TemporaryFile() as output:
            inherited = signal.getsignal(signal.SIGCHLD)
            try:
                # An explicit SIG_IGN makes Linux auto-reap the guardian.
                if inherited == signal.SIG_IGN:
                    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
                with owned_session(command, finish_guardian, env=env, stdin=subprocess.PIPE, stdout=output,
                                   stderr=subprocess.STDOUT) as guardian:
                    # Popen.wait synthesizes success on ECHILD. Only a kernel
                    # exit status can establish a pass or a worker skip.
                    waited = _wait(guardian.pid, 65)
                    if waited is None:
                        raise subprocess.TimeoutExpired(command, 65)
                    status = guardian.returncode = os.waitstatus_to_exitcode(waited)
            finally:
                if inherited == signal.SIG_IGN:
                    signal.signal(signal.SIGCHLD, inherited)
            if status == 77:
                output.seek(0)
                self.skipTest(output.read().decode(errors='replace').splitlines()[-1])
            if status:
                output.seek(0)
                self.fail(f'subreaper exited {status}\n{output.read().decode(errors="replace")}')

    def enable_subreaper(self):
        # Called only by the two dedicated interpreters. Neither starts with
        # existing children. The test runner keeps its ordinary parent role.
        if ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
            raise OSError(ctypes.get_errno(), 'cannot enable the test subreaper')
        self._in_subreaper = True
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)

    @staticmethod
    def direct_children():
        children = Path('/proc/self/task') / str(os.getpid()) / 'children'
        return {int(pid) for pid in children.read_text().split()}

    @staticmethod
    def _stop_live_child(pid, *, already_signalled=False):
        try:
            if os.waitpid(pid, os.WNOHANG)[0]:
                return False
        except ChildProcessError:
            return False
        # A live child of this single-threaded guardian retains its PID.
        if not already_signalled:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        return True

    def cleanup_child(self, pid, deadline=None):
        deadline = time.monotonic() + 5 if deadline is None else deadline
        if self._stop_live_child(pid) and _wait(pid, max(0, deadline - time.monotonic())) is None:
            self.fail('inert child did not exit within the cleanup deadline')

    def cleanup_descendants(self, preserve=frozenset()):
        self.assertTrue(self._in_subreaper, 'descendant cleanup requires a dedicated test process')
        deadline = time.monotonic() + 5
        stopping = set()
        while True:
            # Final teardown is complete only at ECHILD. Reparenting after a
            # killed child can expose another generation on the next pass.
            try:
                os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            except ChildProcessError:
                return
            children = self.direct_children() - preserve
            if preserve and not children:
                return
            if time.monotonic() >= deadline:
                self.fail('inert descendants exceeded the cleanup deadline')
            # An unresponsive child must not delay signalling its siblings or
            # newly adopted grandchildren. Reap only with WNOHANG on each pass.
            stopping = {pid for pid in children
                        if self._stop_live_child(pid, already_signalled=pid in stopping)}
            if stopping:
                time.sleep(.01)


def _run_subreaper_case(module_name, class_name, method_name):
    def timeout(signum, frame):
        raise TimeoutError('subreaper case exceeded its deadline')
    # An ignored SIGINT survives exec. The worker's Ctrl-C tests need the
    # normal Python handler even when the outer launcher ignores the signal.
    signal.signal(signal.SIGINT, signal.default_int_handler)
    signal.signal(signal.SIGALRM, timeout)
    module = importlib.import_module(module_name)
    case = getattr(module, class_name)(method_name)
    case.enable_subreaper()
    case.addCleanup(case.cleanup_descendants)
    case.addCleanup(signal.alarm, 0)
    signal.alarm(30)
    result = unittest.TextTestRunner().run(case)
    if not result.wasSuccessful():
        return 1
    for test, reason in result.skipped:
        if test is case:
            print(' '.join(reason.splitlines()) or 'worker skipped the test')
            return 77
    return 0


def _guard_case(command, timeout=45):
    owner = SubreaperTestCase()
    owner.enable_subreaper()
    def force_reap(signum, frame):
        signal.signal(signal.SIGUSR1, signal.SIG_IGN)
        owner.cleanup_descendants()
        os._exit(1)

    # Install before spawning: cancellation can occur before Popen returns.
    signal.signal(signal.SIGUSR1, force_reap)
    worker = subprocess.Popen(command, stdin=subprocess.DEVNULL, start_new_session=True)
    try:
        # The worker inherits the runner's original mask.
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGUSR1})
        event = wait_for_worker(worker.pid, sys.stdin, timeout)
        if event == 'exit':
            return worker.wait(timeout=5)
        # SIGALRM raises an ordinary timeout inside unittest so its cleanups
        # can run. A stopped or unresponsive worker gets a bounded grace period.
        worker.send_signal(signal.SIGALRM)
        try:
            worker.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        if event == 'cancel':
            raise TimeoutError('subreaper case cancelled by its caller')
        raise TimeoutError('subreaper case exceeded its deadline')
    finally:
        try:
            if worker.poll() is None:
                worker.kill()
                worker.wait(timeout=5)
        finally:
            # Descendants are now adopted here, including detached sessions.
            owner.cleanup_descendants()


if __name__ == '__main__':
    if sys.argv[1] == '--worker':
        sys.exit(_run_subreaper_case(*sys.argv[2:]))
    sys.exit(_guard_case([sys.executable, '-B', __file__, '--worker', *sys.argv[1:]]))
