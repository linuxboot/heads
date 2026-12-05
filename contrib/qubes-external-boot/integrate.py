#!/usr/bin/python3
"""V56 exitrd trial: optional installation, RAM candidate and verification only.

No activate/enable/finish/reboot action. The existing datAshur files stay exact.
Release generation embeds reviewed sources and complete known baseline profiles.
The check action reads state only; existing components are never upgraded in place.
"""
from contextlib import contextmanager
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid

FILES = {}  # populated by make-delivery.py
BASELINE_PROFILES = []  # populated by make-delivery.py; never mixed across profiles
SAFE_ENV = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LC_ALL': 'C', 'HOME': '/root'}
LIB = Path('/usr/local/lib/v56-exitrd')
MOD = Path('/usr/lib/dracut/modules.d/98v56-exitrd')
AUTO = Path('/etc/dracut.conf.d/98-v56-exitrd.conf')
RAM = Path('/run/datashur-maint')
COMMON = Path('/usr/local/lib/datashur-maint/common.sh')
BASELINE_PATHS = frozenset({
    '/usr/local/sbin/datashur-maint',
    '/usr/lib/dracut/modules.d/99datashur-maint/module-setup.sh',
    '/etc/dracut.conf.d/99-datashur-maint.conf',
})
UUID_NAMES = ('DS_BOOT_UUID', 'DS_ROOT_UUID', 'DS_DATA_PARTUUID', 'DS_HEADER_PARTUUID')
UUID_PATTERN = r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}'
AUTO_CONFIG = (b'# Build the retained shutdown tools with every datAshur initramfs candidate.\n'
               b'force_add_dracutmodules+=" v56-exitrd "\n')
LOCK_PATHS = (Path('/run/datashur-maint.lock'), Path('/run/v56-exitrd-integration.lock'))
PACKAGES = {'systemd-256.17-1.fc41.x86_64', 'dracut-103-4.fc41.x86_64',
            'util-linux-2.40.4-1.fc41.x86_64'}

GUARD = '''set -euo pipefail
umask 077
ulimit -c 0
. /usr/local/lib/datashur-maint/common.sh
ds_host
ds_boot
ds_swap
ds_ram
ds_crypttab
ds_kernel "$1"
ds_fresh_header
export TMPDIR="$DS_RAM/tmp"
'''
HEADER_VERIFY = GUARD + '''. /usr/local/lib/v56-exitrd/header-verify.sh
verify_image "$1"
'''
BUILD = GUARD + '''image="$DS_RAM/prova-$1.img"
[[ ! -e $image && ! -L $image ]]
# This trial does not produce datashur-maint's activation receipt.
[[ ! -e "$DS_RAM/verified-$1.sha256" && ! -L "$DS_RAM/verified-$1.sha256" ]]
dracut --force --fstab --force-add v56-exitrd --tmpdir "$TMPDIR" "$image" "$1"
. /usr/local/lib/v56-exitrd/header-verify.sh
verify_image "$1"
'''


class IntegrationError(Exception):
    pass


def sha(data):
    return hashlib.sha256(data).hexdigest()


def targets():
    return {
        LIB / 'payload-builder.py': FILES['payload-builder.py'].encode(),
        LIB / 'candidate-verify.py': FILES['candidate-verify.py'].encode(),
        LIB / 'header-verify.sh': FILES['header-verify.sh'].encode(),
        MOD / 'stage-exitrd.sh': FILES['stage-exitrd.sh'].encode(),
        # Publish the module entry last, after all dependencies are present.
        MOD / 'module-setup.sh': FILES['module-setup.sh'].encode(),
    }


@contextmanager
def deferred_spawn_signals():
    """Queue handled signals until explicitly dispatched or the scope ends.

    These CLI programs spawn on the main thread. Temporary Python handlers do
    not block signals in the child: exec resets caught handlers to defaults.
    Ignored/default dispositions are left unchanged, and no preexec_fn is used.
    query dispatches at safe read boundaries, keeping cleanup uninterrupted.
    """
    saved, pending = {}, []
    def defer(signum, frame):
        pending.append((signum, frame))
    def dispatch_pending():
        while pending:
            signum, frame = pending.pop(0)
            saved[signum](signum, frame)
    try:
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            handler = signal.getsignal(signum)
            if callable(handler):
                saved[signum] = handler
                signal.signal(signum, defer)
        yield dispatch_pending
    finally:
        # Child acquisition or cleanup has finished. Block only while restoring
        # every handler so a signal cannot interrupt restoration halfway through.
        # This mask is never active during Popen or inherited by its child.
        previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, saved)
        try:
            for signum, handler in saved.items():
                signal.signal(signum, handler)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        for signum, frame in pending:
            saved[signum](signum, frame)


def wait_for_exit(process, timeout, check_signals=None):
    """Wait within a deadline without allocating descriptors or reaping."""
    deadline = time.monotonic() + timeout
    while True:
        if check_signals is not None:
            check_signals()
        exited = os.waitid(os.P_PID, process.pid,
                           os.WEXITED | os.WNOWAIT | os.WNOHANG)
        if exited is not None:
            return exited
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(process.args, timeout)
        time.sleep(min(remaining, .05))


def query_output(process, timeout, *, stop_at_exit=False, check_signals=None):
    """Drain both pipes without reaping the process-group leader.

    communicate()/wait()/poll() can release the PID, including when handling
    KeyboardInterrupt. WNOWAIT keeps it reserved until query sends its final
    group signal. During cleanup, leader exit is enough: remaining group
    members need not close their pipes before the final SIGKILL.
    """
    deadline = time.monotonic() + timeout
    output = {process.stdout: [], process.stderr: []}
    with selectors.DefaultSelector() as selector:
        for stream in output:
            if not stream.closed:
                selector.register(stream, selectors.EVENT_READ)
        while True:
            if check_signals is not None:
                check_signals()
            exited = os.waitid(os.P_PID, process.pid,
                               os.WEXITED | os.WNOWAIT | os.WNOHANG)
            if exited is not None and (stop_at_exit or not selector.get_map()):
                return tuple(b''.join(output[stream]) for stream in output)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(process.args, timeout,
                                                output=b''.join(output[process.stdout]),
                                                stderr=b''.join(output[process.stderr]))
            interval = min(remaining, .05)
            if not selector.get_map():
                time.sleep(interval)
                continue
            for key, _ in selector.select(interval):
                data = os.read(key.fd, 32768)
                if not data:
                    selector.unregister(key.fileobj)
                    key.fileobj.close()
                elif not stop_at_exit:
                    output[key.fileobj].append(data)


def query(argv, timeout=30):
    # The verifier owns children in separate sessions. SIGTERM lets its signal
    # handler unwind and reap them before a bounded forced-termination fallback.
    process = None
    try:
        # Install before acquiring the child, retaining the same handlers until
        # after reaping it. Dispatch only during normal capture (at most .05 s
        # between checks), never while entering or performing bounded cleanup.
        with deferred_spawn_signals() as check_signals:
            try:
                process = subprocess.Popen(argv, env=SAFE_ENV, stdin=subprocess.DEVNULL,
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                           start_new_session=True)
                output, _ = query_output(process, timeout, check_signals=check_signals)
                # Final dispatch establishes completion before releasing the
                # leader PID; already queued cancellation still uses cleanup.
                check_signals()
            except BaseException:
                if process is None:
                    raise
                try:
                    try:
                        os.killpg(process.pid, signal.SIGTERM)
                    except ProcessLookupError:
                        pass
                    cleanup_deadline = time.monotonic() + 10
                    try:
                        query_output(process, 10, stop_at_exit=True)
                    except subprocess.TimeoutExpired:
                        pass
                    except Exception:
                        # Even descriptor exhaustion must leave the verifier
                        # time to reap its separate-session children. Use the
                        # same grace deadline and preserve the capture error.
                        try:
                            wait_for_exit(process, max(0, cleanup_deadline - time.monotonic()))
                        except (OSError, subprocess.TimeoutExpired):
                            pass
                finally:
                    # No wait/poll/communicate has reaped the leader yet, so
                    # this numeric PGID cannot have been reused by a new group.
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                raise
            # After successful capture no group signals are needed. Keep this
            # reap outside the cancellation handler: a wait failure must never
            # signal a process-group number that has already been released.
            process.wait(timeout=5)
            if process.returncode:
                raise IntegrationError(f'Check failed: {argv[0]} (exit {process.returncode}).')
            return output.decode().strip()
    finally:
        if process is not None:
            process.stdout.close()
            process.stderr.close()


def trusted_parents(path):
    # Refuse symlinked/writable parents instead of resolving into another tree.
    for parent in reversed(path.parents):
        try:
            info = parent.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise IntegrationError(f'Untrusted directory: {parent}.')


def trusted_bytes(path, limit=2 * 1024 * 1024):
    trusted_parents(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1
                or info.st_mode & 0o022 or info.st_size > limit):
            raise IntegrationError(f'Untrusted file: {path}.')
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise IntegrationError(f'File too large: {path}.')
        return data


def normalize_common(data):
    """Read only four literal UUID assignments; never execute shell content.

    Hash every other byte unchanged. Normalizing these assignments permits the
    same reviewed source on another installation, not arbitrary library changes.
    """
    try:
        text = data.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise IntegrationError('The datashur library is not UTF-8 text.') from exc
    lines = text.splitlines(keepends=True)
    identifiers = {}
    for name in UUID_NAMES:
        candidate = re.compile(r'^[ \t]*(?:export[ \t]+)?' + name + r'[ \t]*=')
        positions = [i for i, line in enumerate(lines) if candidate.match(line)]
        if len(positions) != 1:
            raise IntegrationError(f'Expected exactly one literal {name} assignment.')
        index = positions[0]
        line = lines[index]
        ending = '\r\n' if line.endswith('\r\n') else '\n' if line.endswith('\n') else ''
        body = line[:-len(ending)] if ending else line
        literal = re.fullmatch(name + r"=(?:'(" + UUID_PATTERN + r")'|\"(" +
                               UUID_PATTERN + r")\"|(" + UUID_PATTERN + r"))", body)
        if literal is None:
            raise IntegrationError(f'{name} must be a literal lowercase UUID.')
        identifiers[name] = next(value for value in literal.groups() if value is not None)
        lines[index] = f"{name}='<{name}>'" + ending
    return ''.join(lines).encode('utf-8'), identifiers


def host_check(check_versions=True):
    if os.geteuid() != 0:
        raise IntegrationError('Run with sudo in the intended dom0.')
    if not isinstance(BASELINE_PROFILES, list) or not BASELINE_PROFILES:
        raise IntegrationError('The delivery has no reviewed baseline profiles.')
    normalized, identifiers = normalize_common(trusted_bytes(COMMON))
    common_digest = sha(normalized)
    installed = {name: sha(trusted_bytes(Path(name))) for name in BASELINE_PATHS}
    matches = []
    seen_names = set()
    for profile in BASELINE_PROFILES:
        if (not isinstance(profile, dict) or set(profile) != {'name', 'common_sha256', 'files'}
                or not isinstance(profile['name'], str) or not profile['name']
                or profile['name'] in seen_names
                or not isinstance(profile['common_sha256'], str)
                or not re.fullmatch(r'[0-9a-f]{64}', profile['common_sha256'])
                or not isinstance(profile['files'], dict)
                or set(profile['files']) != BASELINE_PATHS
                or any(not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}', value)
                       for value in profile['files'].values())):
            raise IntegrationError('Invalid reviewed baseline profile in delivery.')
        seen_names.add(profile['name'])
        if common_digest == profile['common_sha256'] and installed == profile['files']:
            matches.append(profile['name'])
    if not matches:
        raise IntegrationError('The installed datashur files do not match a complete reviewed profile.')
    if query(['findmnt', '-nro', 'UUID', '-M', '/']) != identifiers['DS_ROOT_UUID']:
        raise IntegrationError('The expected root filesystem was not confirmed.')
    if check_versions:
        actual = set(query(['rpm', '-q', 'systemd', 'dracut', 'util-linux']).splitlines())
        if actual != PACKAGES:
            raise IntegrationError('Packages differ from the reviewed integration versions.')
        if Path('/sys/fs/selinux/enforce').exists():
            raise IntegrationError('Enabled SELinux requires a separate review.')
    return matches[0]


@contextmanager
def acquired_locks():
    """Coordinate both the reviewed maintenance CLI and the earlier installer.

    Existing lock files are deliberately kept, so waiting processes always use
    the same inode. The read-only check action does not call this function.
    """
    descriptors = []
    try:
        for path in LOCK_PATHS:
            trusted_parents(path)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
            descriptors.append(fd)
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0
                    or info.st_nlink != 1 or info.st_mode & 0o077):
                raise IntegrationError(f'Invalid coordination file: {path}.')
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise IntegrationError(f'Another operation holds the lock: {path}.') from exc
        yield
    finally:
        for fd in reversed(descriptors):
            os.close(fd)


def fsync_dir(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def staging_directory(path):
    """Keep unfinished sources outside directories with exact inventories."""
    directory = path.parent.parent if path.parent in (LIB, MOD) else path.parent
    trusted_parents(directory / 'placeholder')
    if directory != path.parent:
        mounts = []
        for parent in (directory, path.parent):
            fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                fields = Path(f'/proc/self/fdinfo/{fd}').read_text(encoding='ascii').splitlines()
                ids = [line.split()[1] for line in fields if line.startswith('mnt_id:')]
                if len(ids) != 1 or not ids[0].isdigit():
                    raise IntegrationError('Cannot confirm the source staging mount.')
                mounts.append((os.fstat(fd).st_dev, ids[0]))
            finally:
                os.close(fd)
        if mounts[0] != mounts[1]:
            raise IntegrationError('Source staging must share the destination mount.')
    return directory


def fsync_publication(path, directory):
    fsync_dir(path.parent)
    if directory != path.parent:
        fsync_dir(directory)


def rename_no_replace(source, destination):
    """Linux atomic publication; fail closed if no-replace is unsupported."""
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        rename = libc.renameat2
    except AttributeError as exc:
        raise IntegrationError('Atomic no-replace publication is unavailable.') from exc
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    # AT_FDCWD = -100; RENAME_NOREPLACE = 1. No overwrite-capable fallback.
    if rename(-100, os.fsencode(source), -100, os.fsencode(destination), 1) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(destination))


def atomic_new(path, data, mode=0o644):
    """Publish complete bytes exclusively; never overwrite another pathname."""
    trusted_parents(path)
    directory = staging_directory(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(prefix='.v56-exitrd-', dir=directory, delete=False) as out:
            temporary = Path(out.name)
            os.fchmod(out.fileno(), mode)
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        rename_no_replace(temporary, path)
        temporary = None
        fsync_publication(path, directory)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def trial_only():
    if AUTO.exists() or AUTO.is_symlink():
        raise IntegrationError('Automatic inclusion already exists: this is no longer the initial trial stage.')


def check_components():
    for path, data in targets().items():
        if trusted_bytes(path) != data:
            raise IntegrationError(f'Component differs from this delivery: {path}.')


def component_state():
    """Validate the entire current component set without writing anything."""
    expected = targets()
    present = 0
    for directory in (LIB, MOD):
        trusted_parents(directory / 'placeholder')
        if directory.exists() and not set(directory.iterdir()) <= set(expected):
            raise IntegrationError(f'Unexpected files in directory: {directory}.')
    for path, data in expected.items():
        trusted_parents(path)
        if path.exists() or path.is_symlink():
            if trusted_bytes(path) != data:
                raise IntegrationError(f'Existing file differs from this delivery: {path}.')
            present += 1
    if AUTO.exists() or AUTO.is_symlink():
        if trusted_bytes(AUTO) != AUTO_CONFIG:
            raise IntegrationError('Existing automatic inclusion configuration differs from this delivery.')
        if present != len(expected):
            raise IntegrationError('Automatic inclusion exists but the component set is incomplete.')
        return 'installed-enabled'
    if present == len(expected):
        return 'installed-trial'
    return 'partially-installed' if present else 'not-installed'


def install():
    state = component_state()
    expected = targets()
    missing = {path: data for path, data in expected.items() if not path.exists()}
    # Complete preflight above precedes every write. Exact partial installs can
    # be resumed, but modified or unrelated files are never replaced.
    for directory in (LIB, MOD):
        if not directory.exists():
            directory.mkdir(mode=0o755)
            directory.chmod(0o755)
    for path in missing:
        staging_directory(path)  # Check every required mount before publication.
    for path, data in missing.items():
        if path == MOD / 'module-setup.sh':
            # A retry may retain a dependency renamed before its directory was
            # synced. Make those entries durable before exposing the module,
            # including when LIB and MOD reside on independent filesystems.
            for directory in (LIB, MOD):
                fsync_dir(directory)
                fsync_dir(directory.parent)
        atomic_new(path, data)
    check_components()
    # A prior process may have stopped after the last rename but before its
    # directory syncs. Finish them even when every component already matches.
    # Existing components need no rename or staging-mount compatibility check.
    for directory in (LIB, MOD):
        fsync_dir(directory)
        fsync_dir(directory.parent)
    if state == 'installed-enabled':
        print('EXITRD_ALREADY_INSTALLED_AND_ENABLED')
        print('All components and the existing configuration match; no components changed.')
        return
    print('EXITRD_INSTALLED_FOR_TRIAL')
    print('No image rebuilt. Automatic inclusion has not been enabled.')


def uninstall_staged():
    trial_only()
    ready = Path('/run/initramfs/etc/v56-exitrd/READY')
    if ready.exists() or ready.is_symlink():
        raise IntegrationError('Exitrd is active in RAM: use the recovery procedure for the trial image.')
    expected = targets()
    for directory in (LIB, MOD):
        trusted_parents(directory / 'placeholder')
        if directory.exists() and not set(directory.iterdir()) <= set(expected):
            raise IntegrationError(f'Unexpected files in directory: {directory}.')
    for path, data in expected.items():
        if path.exists() or path.is_symlink():
            if trusted_bytes(path) != data:
                raise IntegrationError(f'File changed: refusing to remove {path}.')
    # Remove the optional module entry first, then its private dependencies.
    for path in reversed(list(expected)):
        if path.exists():
            path.unlink()
    for directory in (MOD, LIB):
        if directory.exists():
            directory.rmdir()
    print('TRIAL_COMPONENTS_REMOVED')
    print('This command did not modify or restore boot images.')


def kernel_paths(kernel):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._+-]{0,150}', kernel):
        raise IntegrationError('Invalid kernel name.')
    return RAM / f'prova-{kernel}.img', RAM / f'exitrd-checked-{kernel}.json'


def guarded(argv, log):
    """Keep dracut diagnostics only in the existing protected maintenance RAM."""
    with log.open('xb') as stream:
        proc = None
        # Keep handled signals queued throughout ownership and cleanup, just as
        # query does. The log is a regular file, so no pipe capture is needed.
        with deferred_spawn_signals() as check_signals:
            try:
                proc = subprocess.Popen(argv, env=SAFE_ENV, stdin=subprocess.DEVNULL,
                                        stdout=stream, stderr=subprocess.STDOUT, start_new_session=True)
                exited = wait_for_exit(proc, 600, check_signals=check_signals)
                result = exited.si_status if exited.si_code == os.CLD_EXITED else -exited.si_status
                if result:
                    raise IntegrationError(f'Build/verification interrupted ({result}); details remain only in {log}.')
                # Establish completion while the leader is still waitable:
                # queued cancellation uses cleanup; later signals follow completion.
                check_signals()
            except BaseException:
                if proc is None:
                    raise
                # WNOWAIT reserves the leader PID through this final signal,
                # including a nonzero exit or an interruption of the wait.
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                raise
            # A successful reap must not enter a branch that signals the group.
            proc.wait(timeout=5)


def maintenance_guard(kernel):
    query(['/bin/bash', '-c', GUARD, 'exitrd-guard', kernel], timeout=60)


def image_digest(path):
    trusted_parents(path)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        before = os.fstat(stream.fileno())
        if (not stat.S_ISREG(before.st_mode) or before.st_uid != 0
                or before.st_nlink != 1 or before.st_mode & 0o077
                or not 0 < before.st_size <= 1024 * 1024 * 1024):
            raise IntegrationError('Candidate is not a private regular file.')
        digest = hashlib.sha256()
        total = 0
        while block := stream.read(1024 * 1024):
            total += len(block)
            if total > 1024 * 1024 * 1024:
                raise IntegrationError('Candidate exceeds the size limit.')
            digest.update(block)
        after = os.fstat(stream.fileno())
        fields = ('st_dev', 'st_ino', 'st_size', 'st_mtime_ns', 'st_ctime_ns')
        current = path.lstat()
        if any(getattr(before, field) != getattr(item, field) for item in (after, current) for field in fields):
            raise IntegrationError('Candidate changed during the read.')
        return digest.hexdigest()


def verify(kernel):
    image, receipt = kernel_paths(kernel)
    check_components()
    maintenance_guard(kernel)
    original_digest = image_digest(image)
    # Top-level invocation keeps the unchanged function's errexit semantics.
    query(['/bin/bash', '-c', HEADER_VERIFY, 'exitrd-header-verify', kernel], timeout=120)
    result = json.loads(query(['/usr/bin/python3', '-I', str(LIB / 'candidate-verify.py'),
                               '--image', str(image), '--kernel', kernel], timeout=240))
    if (not isinstance(result, dict) or result.get('schema') != 1
            or result.get('status') != 'verified' or result.get('kernel') != kernel
            or result.get('verification') != 'static-only'
            or result.get('image_sha256') != original_digest
            or not isinstance(result.get('payload_sha256'), str)
            or not re.fullmatch(r'[a-f0-9]{64}', result['payload_sha256'])):
        raise IntegrationError('Invalid verifier report.')
    check_components()
    maintenance_guard(kernel)
    if image_digest(image) != original_digest:
        raise IntegrationError('Candidate changed after verification.')
    record = (json.dumps(result, indent=2, sort_keys=True) + '\n').encode()
    if receipt.exists() or receipt.is_symlink():
        if trusted_bytes(receipt) != record:
            raise IntegrationError('A different candidate report exists: refusing to overwrite it.')
    else:
        atomic_new(receipt, record, mode=0o600)
    print(json.dumps(result, indent=2))
    print('EXITRD_CANDIDATE_VERIFIED_IN_RAM')
    print('This is not a boot or shutdown test. Nothing was copied to /boot.')
    print('The report applies only to this hash; it does not enable datashur-maint activate.')


def candidate(kernel):
    trial_only()
    image, receipt = kernel_paths(kernel)
    check_components()
    maintenance_guard(kernel)
    for path in (image, receipt, RAM / f'verified-{kernel}.sha256'):
        if path.exists() or path.is_symlink():
            raise IntegrationError(f'Earlier material exists: {path}. Refusing to overwrite it.')
    log = RAM / f'exitrd-build-{kernel}-{uuid.uuid4().hex}.log'
    print('BUILDING_EXITRD_CANDIDATE_IN_RAM', flush=True)
    guarded(['/bin/bash', '-c', BUILD, 'exitrd-candidate', kernel], log)
    verify(kernel)


def main():
    actions = {'check', 'install', 'candidate', 'verify', 'uninstall-staged'}
    args = sys.argv[1:]
    if (not args or args[0] not in actions or len(args) > 2
            or (len(args) == 2 and args[0] not in {'candidate', 'verify'})):
        print('Usage: sudo python3 -I exitrd-r6.py check | install | candidate [KERNEL] | verify [KERNEL] | uninstall-staged', file=sys.stderr)
        return 2
    try:
        os.umask(0o077)
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        sys.dont_write_bytecode = True
        for sig in (signal.SIGHUP, signal.SIGTERM):
            signal.signal(sig, lambda _s, _f: (_ for _ in ()).throw(KeyboardInterrupt()))
        if set(FILES) != {'payload-builder.py', 'candidate-verify.py', 'header-verify.sh', 'stage-exitrd.sh', 'module-setup.sh'}:
            raise IntegrationError('Incomplete delivery.')
        if args[0] == 'check':
            profile = host_check()
            state = component_state()
            print(json.dumps({'profile': profile, 'state': state, 'files_changed': False}, sort_keys=True))
            return 0
        # Acquire both locks before inspecting mutable installed state.
        with acquired_locks():
            host_check(check_versions=args[0] != 'uninstall-staged')
            if args[0] == 'install':
                install()
            elif args[0] == 'uninstall-staged':
                uninstall_staged()
            else:
                kernel = args[1] if len(args) == 2 else os.uname().release
                (candidate if args[0] == 'candidate' else verify)(kernel)
        return 0
    except KeyboardInterrupt:
        print('INTEGRATION_INTERRUPTED. This tool does not activate images.', file=sys.stderr)
        return 130
    except (IntegrationError, OSError, ValueError, subprocess.SubprocessError) as exc:
        print(f'INTEGRATION_INTERRUPTED: {exc}', file=sys.stderr)
        print('This tool does not activate images.', file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
