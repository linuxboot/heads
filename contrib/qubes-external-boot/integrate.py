#!/usr/bin/python3
"""V56 exitrd trial: optional installation, RAM candidate and verification only.

No activate/enable/finish/reboot action. The existing datAshur files stay exact.
Release generation embeds reviewed sources and complete known baseline profiles.
The check action reads state only; existing components are never upgraded in place.
"""
from contextlib import ExitStack, contextmanager, nullcontext, suppress
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import selectors
import shlex
import shutil
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import time
import types
import uuid

FILES = {}  # populated by make-delivery.py
BASELINE_PROFILES = []  # populated by make-delivery.py; never mixed across profiles
SAFE_ENV = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LC_ALL': 'C', 'HOME': '/root'}
LIB = Path('/usr/local/lib/v56-exitrd')
MOD = Path('/usr/lib/dracut/modules.d/98v56-exitrd')
AUTO = Path('/etc/dracut.conf.d/98-v56-exitrd.conf')
RAM = Path('/run/datashur-maint')
READY_PATH = Path('/run/initramfs/etc/v56-exitrd/READY')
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
# Linux x86 FS_IOC_GETFLAGS is _IOR('f', 1, long) and returns an int.
FS_IOC_GETFLAGS = 0x80006601 | (struct.calcsize('l') << 16)
FS_IMMUTABLE_FL = 0x10
FS_APPEND_FL = 0x20
VERIFIER_ERROR_LIMIT = 512
# Only forward complete, fixed records emitted by the bundled verifier. Other
# diagnostics may contain archive-controlled names or data from the image.
VERIFIER_ERRORS = {
    json.dumps({'reason': reason, 'status': 'failed'}, sort_keys=True).encode() + b'\n': reason
    for reason in (
        'Installed source inventory differs from the build', 'Installed source checksum differs from the build',
        'Installed source changed while reading', 'Installed source was replaced while reading',
        'Installed OpenSSL providers differ from the build', 'Installed ELF changed during verification',
        'Copied ELF inventory differs from installed sources', 'Verifier installation changed during verification',
        'Outer payload checksum does not match', 'Payload checksums are incomplete or do not match',
        'Unsupported outer archive compression', 'Duplicate or nonregular protected outer member',
        'Missing or non-directory protected outer parent', 'Invalid outer archive checksum or selected bytes',
        'Missing protected outer archive member',
        'Insufficient LZ4 padding for the Heads overlay',
        'Payload metadata does not match the candidate', 'Payload inventory does not match metadata',
        'Embedded boot hook differs from the installed hook', 'Required outer dracut modules are absent or malformed',
        'Internal and external metadata disagree', 'Systemd configuration checksum does not match',
        'Unexpected metadata schema fields', 'Selected member could not be read',
        'Candidate changed during verification', 'Candidate was replaced before reading', 'Member read timed out',
    )
}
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
export TMPDIR="$2"
export V56_EXITRD_SCRATCH="$2"
[[ ! -e $image && ! -L $image ]]
# This trial does not produce datashur-maint's activation receipt.
[[ ! -e "$DS_RAM/verified-$1.sha256" && ! -L "$DS_RAM/verified-$1.sha256" ]]
output="$2/prova-$1.img"
if ! declare -F ds_trial_output >/dev/null; then
    # Reviewed older guards accept only the canonical RAM candidate. Reserve
    # that name exclusively and retain its inode for cleanup on failure.
    : > "$2/legacy-output"
    ln -T -- "$2/legacy-output" "$image"
    output=$image
fi
dracut --force --fstab --no-uefi --force-add v56-exitrd --tmpdir "$TMPDIR" "$output" "$1"
. /usr/local/lib/v56-exitrd/header-verify.sh
verify_image "$1" "$output"
'''


class IntegrationError(Exception):
    pass


class BuildNotStopped(IntegrationError):
    """The build may still need its private workspace."""


class StagingMountMismatch(IntegrationError):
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
def deferred_spawn_signals(*, preserve_error=False):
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
    def restore():
        # Child acquisition or cleanup has finished. Block only while restoring
        # every handler so a signal cannot interrupt restoration halfway through.
        # This mask is never active during Popen or inherited by its child.
        previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, saved)
        try:
            for signum, handler in saved.items():
                signal.signal(signum, handler)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        dispatch_pending()

    try:
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            handler = signal.getsignal(signum)
            if callable(handler):
                saved[signum] = handler
                signal.signal(signum, defer)
        yield dispatch_pending
    except BaseException:
        # Keep the original build or verification error through candidate cleanup.
        # Other callers deliver a fresh cancellation even during error recovery.
        try:
            restore()
        except KeyboardInterrupt:
            if not preserve_error:
                raise
        raise
    else:
        restore()


def wait_for_exit(process, timeout, check_signals=None, *, deadline=None):
    """Wait within a deadline without allocating descriptors or reaping."""
    if deadline is None:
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


def query_output(process, timeout, *, stop_at_exit=False, check_signals=None, deadline=None):
    """Drain both pipes without reaping the process-group leader.

    communicate()/wait()/poll() can release the PID, including when handling
    KeyboardInterrupt. WNOWAIT keeps it reserved until query sends its final
    group signal. During cleanup, leader exit is enough: remaining group
    members need not close their pipes before the final SIGKILL.
    """
    if deadline is None:
        deadline = time.monotonic() + timeout
    output = []
    errors = bytearray()
    with selectors.DefaultSelector() as selector:
        for stream in (process.stdout, process.stderr):
            if not stream.closed:
                selector.register(stream, selectors.EVENT_READ)
        while True:
            if check_signals is not None:
                check_signals()
            exited = os.waitid(os.P_PID, process.pid,
                               os.WEXITED | os.WNOWAIT | os.WNOHANG)
            if exited is not None and (stop_at_exit or not selector.get_map()):
                return b''.join(output), bytes(errors)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(process.args, timeout,
                                                output=b''.join(output), stderr=bytes(errors))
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
                    if key.fileobj is process.stdout:
                        output.append(data)
                    elif len(errors) <= VERIFIER_ERROR_LIMIT:
                        # Drain the entire pipe. One extra byte marks truncation.
                        errors.extend(data[:VERIFIER_ERROR_LIMIT + 1 - len(errors)])


def query(argv, timeout=30, *, maintenance_lock_fd=None, supervised=False, operation=None, check_signals=None):
    # A supervised verifier keeps its readers in this exclusive process group.
    # Other commands retain the graceful separate-session cleanup contract.
    process = None
    try:
        # Install before acquiring the child, retaining the same handlers until
        # after reaping it. Dispatch only during normal capture (at most .05 s
        # between checks), never while entering or performing bounded cleanup.
        scope = deferred_spawn_signals() if check_signals is None else nullcontext(check_signals)
        with scope as check_signals:
            check_signals()
            try:
                process = subprocess.Popen(argv, env=SAFE_ENV, stdin=subprocess.DEVNULL,
                                           stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                           start_new_session=True,
                                           pass_fds=(() if maintenance_lock_fd is None
                                                     else (maintenance_lock_fd,)))
                output, errors = query_output(process, timeout, check_signals=check_signals)
                # Final dispatch establishes completion before releasing the
                # leader PID; already queued cancellation still uses cleanup.
                check_signals()
                if supervised:
                    # Readers/descendants belong to this group even if their
                    # verifier exits first. Reserve its PGID through the last
                    # signal on successful and nonzero capture as well.
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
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
                        query_output(process, 10, stop_at_exit=True, deadline=cleanup_deadline)
                    except subprocess.TimeoutExpired:
                        pass
                    except Exception:
                        # Even descriptor exhaustion must leave the verifier
                        # time to reap its separate-session children. Use the
                        # same grace deadline and preserve the capture error.
                        try:
                            wait_for_exit(process, 10, deadline=cleanup_deadline)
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
            # Keep this reap outside the cancellation handler: a wait failure
            # must never signal a process-group number already released.
            process.wait(timeout=5)
            if process.returncode:
                label = f'{operation} failed' if operation else f'Check failed: {argv[0]}'
                message = f'{label} (exit {process.returncode}).'
                if supervised and process.returncode == 1 and errors in VERIFIER_ERRORS:
                    message += ' ' + VERIFIER_ERRORS[errors] + '.'
                raise IntegrationError(message)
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


def check_host_sources(sources=None, *, check_versions=True):
    if os.geteuid() != 0:
        raise IntegrationError('Run with sudo in the intended dom0.')
    if not isinstance(BASELINE_PROFILES, list) or not BASELINE_PROFILES:
        raise IntegrationError('The delivery has no reviewed baseline profiles.')
    if sources is None:
        sources = {path: trusted_bytes(path) for path in (COMMON, *map(Path, BASELINE_PATHS))}
    normalized, identifiers = normalize_common(sources[COMMON])
    common_digest = sha(normalized)
    installed = {name: sha(sources[Path(name)]) for name in BASELINE_PATHS}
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
    return matches[0], identifiers


def host_check(check_versions=True):
    profile, _ = check_host_sources(check_versions=check_versions)
    return profile


# Only an exclusive 0600 creator writes this to the otherwise unused file.
# Published callers open it without truncation. Never mark an existing inode.
PRIVATE_LOCK_MARKER = b'datashur-maint: created private v1\n'


def open_lock(path):
    flags = os.O_NOFOLLOW | os.O_NONBLOCK
    if path != LOCK_PATHS[0]:
        return os.open(path, flags | os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        fd = os.open(path, flags | os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return os.open(path, flags | os.O_RDWR)
    try:
        if os.write(fd, PRIVATE_LOCK_MARKER) != len(PRIVATE_LOCK_MARKER):
            raise IntegrationError('Incomplete maintenance lock marker.')
    except BaseException:
        os.close(fd)
        raise
    return fd


def validate_lock(path, fd):
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_nlink != 1:
        raise IntegrationError(f'Invalid coordination file: {path}.')
    mode = stat.S_IMODE(info.st_mode)
    if path == LOCK_PATHS[0] and mode == 0o644:
        raise IntegrationError(f'Public maintenance lock: {path}. Stop maintenance, reboot and retry on fresh /run.')
    if mode & 0o077 or (path == LOCK_PATHS[0] and mode != 0o600):
        raise IntegrationError(f'Invalid coordination file: {path}.')


def check_private_lock(fd):
    if os.pread(fd, len(PRIVATE_LOCK_MARKER) + 1, 0) == PRIVATE_LOCK_MARKER:
        return
    # A separate open description (including one predating a chmod) prevents
    # a write lease. Duplicates of our own open description do not. Keep SIGIO
    # handling local to a short-lived helper; never attest this old inode.
    probe = """import fcntl, signal, sys
signal.signal(signal.SIGIO, signal.SIG_IGN)
fd = int(sys.argv[1])
try:
    fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_WRLCK)
    fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_UNLCK)
except OSError as exc:
    sys.exit(str(exc))
"""
    result = subprocess.run(['/usr/bin/python3', '-I', '-c', probe, str(fd)],
                            pass_fds=(fd,), capture_output=True, text=True, check=False)
    if result.returncode:
        raise IntegrationError('Cannot verify private maintenance lock. Close other users of the lock or reboot '
                               f'and start the updated tool first. {result.stderr.strip()}')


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
            fd = open_lock(path)
            # Child processes redirect stdio; never use one of those numbers
            # for a lock, even if the caller started with a closed stream.
            if fd < 3:
                try:
                    lock_fd = fcntl.fcntl(fd, fcntl.F_DUPFD_CLOEXEC, 3)
                finally:
                    os.close(fd)
                fd = lock_fd
            descriptors.append(fd)
            validate_lock(path, fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise IntegrationError(f'Another operation holds the lock: {path}.') from exc
        validate_lock(LOCK_PATHS[0], descriptors[0])
        check_private_lock(descriptors[0])
        # Only the maintenance lock is shared with a build child. The second
        # integration lock remains private to this controller.
        yield descriptors[0]
    finally:
        for fd in reversed(descriptors):
            os.close(fd)


def fsync_dir(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def require_replaceable_inode(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        raw = fcntl.ioctl(fd, FS_IOC_GETFLAGS, bytes(struct.calcsize('l')))
    except OSError as exc:
        raise IntegrationError(f'Cannot verify filesystem attributes for {path}: {exc.strerror}.') from exc
    finally:
        os.close(fd)
    flags = struct.unpack_from('=I', raw)[0]
    if flags & (FS_IMMUTABLE_FL | FS_APPEND_FL):
        raise IntegrationError(f'Cannot modify entries with immutable or append-only attributes on {path}.')


def mount_identity(path, *, directory=False):
    """Distinguish bind mounts too, even when they share the same st_dev."""
    fd = os.open(path, os.O_PATH | os.O_NOFOLLOW | (os.O_DIRECTORY if directory else 0))
    try:
        fields = Path(f'/proc/self/fdinfo/{fd}').read_text(encoding='ascii').splitlines()
        ids = [line.partition(':')[2].strip() for line in fields if line.startswith('mnt_id:')]
        if len(ids) != 1 or not ids[0].isdigit():
            raise IntegrationError(f'Cannot confirm mount identity for {path}.')
        return os.fstat(fd).st_dev, ids[0]
    finally:
        os.close(fd)


def staging_parent(path):
    """Keep unfinished sources outside directories with exact inventories."""
    return path.parent.parent if path.parent in (LIB, MOD) else path.parent


def staging_directory(path):
    directory = staging_parent(path)
    trusted_parents(directory / 'placeholder')
    if directory != path.parent:
        if mount_identity(directory, directory=True) != mount_identity(path.parent, directory=True):
            raise StagingMountMismatch(f'Source staging must share the destination mount for {path}.')
    return directory


def fsync_publication(path, directory):
    fsync_dir(path.parent)
    if directory != path.parent:
        fsync_dir(directory)


def rename_atomic(source, destination, flags):
    """Linux renameat2 with explicit flags; never fall back to ordinary rename."""
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        rename = libc.renameat2
    except AttributeError as exc:
        raise IntegrationError('Atomic renameat2 publication is unavailable.') from exc
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    # AT_FDCWD = -100.
    if rename(-100, os.fsencode(source), -100, os.fsencode(destination), flags) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(destination))


def rename_no_replace(source, destination):
    rename_atomic(source, destination, 1)  # RENAME_NOREPLACE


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
    if READY_PATH.exists() or READY_PATH.is_symlink():
        raise IntegrationError('Exitrd is active in RAM: use the recovery procedure for the trial image.')
    expected = targets()
    directory_mounts = {}
    for directory in (LIB, MOD):
        trusted_parents(directory / 'placeholder')
        if not directory.exists():
            continue
        directory_mounts[directory] = mount_identity(directory, directory=True)
        if directory_mounts[directory] != mount_identity(directory.parent, directory=True):
            raise IntegrationError(f'Refusing to remove mount point: {directory}.')
        if os.statvfs(directory).f_flag & os.ST_RDONLY:
            raise IntegrationError(f'Cannot uninstall trial components: {directory} is read-only.')
        # unlink changes the component directory; rmdir also changes its parent.
        require_replaceable_inode(directory)
        require_replaceable_inode(directory.parent)
        if not set(directory.iterdir()) <= set(expected):
            raise IntegrationError(f'Unexpected files in directory: {directory}.')
    for path, data in expected.items():
        if path.exists() or path.is_symlink():
            if trusted_bytes(path) != data:
                raise IntegrationError(f'File changed: refusing to remove {path}.')
            if mount_identity(path) != directory_mounts[path.parent]:
                raise IntegrationError(f'Refusing to remove mount point: {path}.')
            require_replaceable_inode(path)
    # Finish removing the module before touching dependencies on another filesystem.
    for directory in (MOD, LIB):
        if directory.exists():
            for path in reversed(expected):
                if path.parent == directory:
                    path.unlink(missing_ok=True)
            directory.rmdir()
        # A previous attempt may have removed the directory before its fsync.
        if directory.parent.exists():
            fsync_dir(directory.parent)
    print('TRIAL_COMPONENTS_REMOVED')
    print('This command did not modify or restore boot images.')


def kernel_paths(kernel):
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._+-]{0,150}', kernel):
        raise IntegrationError('Invalid kernel name.')
    return RAM / f'prova-{kernel}.img', RAM / f'exitrd-checked-{kernel}.json'


BUILD_STOP_TIMEOUT = 5


def wait_for_build_group(proc):
    """Reap the leader and confirm its group is gone within one cleanup budget."""
    deadline = time.monotonic() + BUILD_STOP_TIMEOUT
    proc.wait(timeout=max(0, deadline - time.monotonic()))
    while True:
        try:
            # After reaping the leader, only probe. A reused group number can
            # conservatively retain scratch, but can never receive a signal.
            os.killpg(proc.pid, 0)
        except ProcessLookupError:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(.05, remaining))


def guarded(argv, log, *, maintenance_lock_fd=None, check_signals=None):
    """Keep dracut diagnostics only in the existing protected maintenance RAM."""
    proc = None
    stopped = False
    try:
        with log.open('xb') as stream:
            env = SAFE_ENV if maintenance_lock_fd is None else dict(SAFE_ENV, DS_LOCK_FD=str(maintenance_lock_fd))
            inherited = () if maintenance_lock_fd is None else (maintenance_lock_fd,)
            # Keep handled signals queued throughout ownership and cleanup, just as
            # query does. The log is a regular file, so no pipe capture is needed.
            scope = deferred_spawn_signals() if check_signals is None else nullcontext(check_signals)
            with scope as check_signals:
                try:
                    proc = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL,
                                            stdout=stream, stderr=subprocess.STDOUT, start_new_session=True,
                                            pass_fds=inherited)
                    exited = wait_for_exit(proc, 600, check_signals=check_signals)
                    result = exited.si_status if exited.si_code == os.CLD_EXITED else -exited.si_status
                    if result:
                        raise IntegrationError(f'Build/verification interrupted ({result}); details remain only in {log}.')
                    # Establish completion while the leader is still waitable:
                    # queued cancellation uses cleanup; later signals follow completion.
                    check_signals()
                except BaseException as error:
                    if proc is None:
                        raise
                    # WNOWAIT reserves the leader PID through this final signal,
                    # including a nonzero exit or an interruption of the wait.
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    if isinstance(error, subprocess.TimeoutExpired):
                        print(f'Build timed out; details remain only in {log}.', file=sys.stderr)
                    raise
                finally:
                    if proc is not None:
                        stopped = wait_for_build_group(proc)
    finally:
        # Check after restoring signal handlers: a second cancellation must not
        # hide an unconfirmed reap and make the caller discard a live workspace.
        if proc is not None and not stopped:
            raise BuildNotStopped(f'Could not confirm that build process group {proc.pid} exited.')


def maintenance_guard(kernel, *, for_build=False, check_signals=None):
    query(['/bin/bash', '-c', GUARD, 'exitrd-guard', kernel], timeout=60, operation='Maintenance preflight',
          check_signals=check_signals)
    if for_build:
        # Older recognized common.sh versions validate RAM itself. Check its
        # child independently before allocating scratch there, even on a bind
        # mount of the same filesystem.
        scratch_parent = RAM / 'tmp'
        info = scratch_parent.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != 0
                or stat.S_IMODE(info.st_mode) != 0o700
                or mount_identity(scratch_parent, directory=True) != mount_identity(RAM, directory=True)):
            raise IntegrationError('Trial scratch must be a private root-owned directory on the maintenance RAM mount.')


@contextmanager
def checked_image_hash(image, kernel):
    # Use the verifier embedded in this delivery, including its mount and inode
    # checks, before the controller or its header reader reads the candidate.
    verifier = types.ModuleType('_v56_embedded_candidate_verifier')
    exec(compile(FILES['candidate-verify.py'], '<embedded candidate verifier>', 'exec'), verifier.__dict__)
    try:
        with verifier.checked_image(image, kernel) as (_, digest):
            yield digest
    except verifier.VerifyError as error:
        raise IntegrationError(str(error)) from error


def valid_report(result, kernel):
    fields = {'schema', 'status', 'kernel', 'image_sha256', 'payload_sha256',
              'payload_entries', 'verification'}
    return (isinstance(result, dict) and set(result) == fields
            and type(result['schema']) is int and result['schema'] == 1
            and result['status'] == 'verified' and result['kernel'] == kernel
            and result['verification'] == 'static-only'
            and type(result['payload_entries']) is int and result['payload_entries'] > 0
            and all(isinstance(result[key], str) and re.fullmatch(r'[a-f0-9]{64}', result[key])
                    for key in ('image_sha256', 'payload_sha256')))


def publish_report(receipt, result):
    record = (json.dumps(result, indent=2, sort_keys=True) + '\n').encode()
    if not receipt.exists() and not receipt.is_symlink():
        atomic_new(receipt, record, mode=0o600)
        return
    previous = trusted_bytes(receipt)
    if previous == record:
        return
    try:
        old = json.loads(previous)
    except (ValueError, RecursionError):
        old = None
    if (not valid_report(old, result['kernel'])
            or previous != (json.dumps(old, indent=2, sort_keys=True) + '\n').encode()
            or old['image_sha256'] == result['image_sha256']):
        raise IntegrationError(f'Unrecognized or inconsistent candidate report at {receipt}: refusing to overwrite it.')
    # The caller holds both maintenance locks. Publish a complete replacement
    # only for this recognized stale report; all other atomic_new callers keep
    # their no-overwrite contract.
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(prefix='.v56-exitrd-report-', dir=receipt.parent,
                                         delete=False) as out:
            temporary = Path(out.name)
            os.fchmod(out.fileno(), 0o600)
            out.write(record)
            out.flush()
            os.fsync(out.fileno())
        if trusted_bytes(receipt) != previous:
            raise IntegrationError('Candidate report changed before replacement.')
        os.replace(temporary, receipt)
        temporary = None
        fsync_dir(receipt.parent)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def check_candidate(kernel, image, maintenance_lock_fd, *, check_signals=None):
    check_components()
    maintenance_guard(kernel, check_signals=check_signals)
    with checked_image_hash(image, kernel) as original_digest:
        query(['/bin/bash', '-c', HEADER_VERIFY, 'exitrd-header-verify', kernel], timeout=120,
              maintenance_lock_fd=maintenance_lock_fd, operation='Candidate header verification',
              check_signals=check_signals)
        verifier = ['/usr/bin/python3', '-I', str(LIB / 'candidate-verify.py'),
                    '--image', str(image), '--kernel', kernel, '--supervised']
        if maintenance_lock_fd is not None:
            verifier += ['--maintenance-lock-fd', str(maintenance_lock_fd)]
        result = json.loads(query(verifier, timeout=240, supervised=True, maintenance_lock_fd=maintenance_lock_fd,
                                  operation='Exitrd payload verification', check_signals=check_signals))
        if not valid_report(result, kernel) or result['image_sha256'] != original_digest:
            raise IntegrationError('Invalid verifier report.')
        check_components()
        maintenance_guard(kernel, check_signals=check_signals)
    return result


def still_owns_image(fd, image):
    try:
        return os.path.samestat(os.fstat(fd), image.lstat())
    except FileNotFoundError:
        return False


def verify(kernel, *, maintenance_lock_fd=None, built_image_fd=None):
    image, receipt = kernel_paths(kernel)
    if built_image_fd is None:
        # Standalone verification never owns the image.
        result = check_candidate(kernel, image, maintenance_lock_fd)
    else:
        # Share one queue with the readers so cancellation still reaches their
        # wait loops, but a second signal cannot interrupt the cleanup handoff.
        with deferred_spawn_signals(preserve_error=True) as check_signals:
            try:
                result = check_candidate(kernel, image, maintenance_lock_fd, check_signals=check_signals)
                if not still_owns_image(built_image_fd, image):
                    raise IntegrationError('This build no longer owns the candidate.')
                check_signals()
            except BaseException:
                try:
                    if still_owns_image(built_image_fd, image):
                        image.unlink(missing_ok=True)
                except OSError:
                    print('Could not discard the failed trial image; inspect it before rebuilding.', file=sys.stderr)
                raise
    # A verified image can retry a report write without rebuilding.
    publish_report(receipt, result)
    print(json.dumps(result, indent=2))
    print('EXITRD_CANDIDATE_VERIFIED_IN_RAM')
    print('This is not a boot or shutdown test. Nothing was copied to /boot.')
    print('The report applies only to this image hash. Activation also requires the matching datashur-maint receipt.')


def retain_build_diagnostics(scratch, log):
    """Keep only bounded module diagnostics from this stopped trial in its RAM log."""
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as owner:
        scratch_fd = os.open(scratch, directory_flags)
        owner.callback(os.close, scratch_fd)
        log_fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK)
        output = owner.enter_context(os.fdopen(log_fd, 'ab'))
        if not stat.S_ISREG(os.fstat(log_fd).st_mode):
            raise IntegrationError('Build diagnostic destination is not a regular file.')
        for name in sorted(os.listdir(scratch_fd)):
            if not name.startswith('v56-exitrd.'):
                continue
            try:
                work_fd = os.open(name, directory_flags, dir_fd=scratch_fd)
            except FileNotFoundError:
                continue
            except OSError as error:
                print(f'Could not open exitrd diagnostic directory {name!a}: {error.strerror or error}', file=sys.stderr)
                continue
            with ExitStack() as work:
                work.callback(os.close, work_fd)
                for relative, limit in (('metadata.json', 64 * 1024),
                                        ('builder/dracut.log', 4 * 1024 * 1024)):
                    try:
                        with ExitStack() as source:
                            parent_fd = work_fd
                            parts = relative.split('/')
                            for part in parts[:-1]:
                                parent_fd = os.open(part, directory_flags, dir_fd=parent_fd)
                                source.callback(os.close, parent_fd)
                            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                                         dir_fd=parent_fd)
                            stream = source.enter_context(os.fdopen(fd, 'rb'))
                            if not stat.S_ISREG(os.fstat(fd).st_mode):
                                continue
                            data = stream.read(limit + 1)
                    except FileNotFoundError:
                        continue
                    except OSError as error:
                        print(f'Could not read exitrd diagnostic {name!a}/{relative}: {error.strerror or error}', file=sys.stderr)
                        continue
                    output.write(f'\n[exitrd diagnostic: {name}/{relative}]\n'.encode())
                    output.write(data[:limit])
                    output.write(b'\n[truncated]\n' if len(data) > limit else b'\n')


def owns_legacy_output(claim, image):
    try:
        return os.path.samestat(claim.lstat(), image.lstat())
    except FileNotFoundError:
        return False


def build_trial_image(kernel, maintenance_lock_fd, pin_output):
    trial_only()
    image, _ = kernel_paths(kernel)
    check_components()
    maintenance_guard(kernel, for_build=True)
    for path in (image, RAM / f'verified-{kernel}.sha256'):
        if path.exists() or path.is_symlink():
            raise IntegrationError(f'Earlier material exists: {path}. Refusing to overwrite it.')
    log = RAM / f'exitrd-build-{kernel}-{uuid.uuid4().hex}.log'
    print('BUILDING_EXITRD_CANDIDATE_IN_RAM', flush=True)
    # Keep one signal queue from scratch allocation through final cleanup.
    # The builder dispatches it during its normal wait, while acquisition,
    # termination, publication and scratch removal keep ownership intact.
    with deferred_spawn_signals(preserve_error=True) as check_signals:
        scratch = Path(tempfile.mkdtemp(prefix='exitrd-scratch-', dir=RAM / 'tmp'))
        stage = scratch / image.name
        legacy_claim = scratch / 'legacy-output'

        def cleanup(*, failed):
            try:
                if failed and owns_legacy_output(legacy_claim, image):
                    image.unlink()
                try:
                    retain_build_diagnostics(scratch, log)
                except OSError as error:
                    print(f'Could not retain all exitrd diagnostics: {error}', file=sys.stderr)
            finally:
                shutil.rmtree(scratch)

        try:
            guarded(['/bin/bash', '-c', BUILD, 'exitrd-candidate', kernel, str(scratch)], log,
                    maintenance_lock_fd=maintenance_lock_fd, check_signals=check_signals)
            check_signals()
            source = legacy_claim if legacy_claim.exists() else stage
            # Pin the built inode through publication, cleanup and verification.
            built_image_fd = pin_output(source)
            if source == stage:
                rename_no_replace(stage, image)
            elif not still_owns_image(built_image_fd, image):
                raise IntegrationError('Legacy candidate identity changed; refusing publication.')
            else:
                # Standalone verify requires one link, even if scratch cleanup fails.
                legacy_claim.unlink()
        except BuildNotStopped as error:
            raise BuildNotStopped(f'{error} Trial workspace retained at {scratch}; build log: {log}.') from error
        except BaseException:
            try:
                cleanup(failed=True)
            except BaseException as error:
                # A late cancellation must not replace the original build error.
                if not isinstance(error, KeyboardInterrupt):
                    print(f'Exitrd cleanup reported: {error}', file=sys.stderr)
            raise
        else:
            cleanup(failed=False)


def candidate(kernel, *, maintenance_lock_fd=None):
    fd = None
    def pin_output(path):
        nonlocal fd
        fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
        return fd

    try:
        build_trial_image(kernel, maintenance_lock_fd, pin_output)
    except (KeyboardInterrupt, OSError):
        # A diagnostic lookup failure must preserve the original error.
        with suppress(OSError):
            if fd is not None and still_owns_image(fd, kernel_paths(kernel)[0]) and os.fstat(fd).st_nlink == 1:
                command = shlex.join(['sudo', 'python3', '-I', str(Path(sys.argv[0]).absolute()), 'verify', kernel])
                print('Trial image retained in RAM. Resume verification with:', command, sep='\n', file=sys.stderr)
        raise
    else:
        verify(kernel, maintenance_lock_fd=maintenance_lock_fd, built_image_fd=fd)
    finally:
        if fd is not None:
            os.close(fd)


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
        # SIG_IGN survives exec and auto-reaps children; this CLI owns its waits.
        signal.signal(signal.SIGCHLD, signal.SIG_DFL)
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
        with acquired_locks() as maintenance_lock_fd:
            host_check(check_versions=args[0] != 'uninstall-staged')
            if args[0] == 'install':
                install()
            elif args[0] == 'uninstall-staged':
                uninstall_staged()
            else:
                kernel = args[1] if len(args) == 2 else os.uname().release
                if args[0] == 'candidate':
                    candidate(kernel, maintenance_lock_fd=maintenance_lock_fd)
                else:
                    verify(kernel, maintenance_lock_fd=maintenance_lock_fd)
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
