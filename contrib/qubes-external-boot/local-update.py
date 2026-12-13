#!/usr/bin/python3
"""Narrow, code-only V56 migration. Generate the standalone delivery first."""
import base64
from contextlib import ExitStack
from datetime import datetime, timezone
import errno
import fcntl
import importlib.util
import json
import os
from pathlib import Path
import re
import resource
import shlex
import signal
import stat
import sys
import tempfile

if 'core' not in globals():
    _spec = importlib.util.spec_from_file_location('v56_core', Path(__file__).with_name('integrate.py'))
    core = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(core)

DATASHUR_FILES = {}  # populated by make-local-delivery.py
PREVIOUS_COMMON = ''  # populated by make-local-delivery.py
# Complete exitrd installed by the published 8fffd249 delivery.
R36_EXITRD_HASHES = {
    'payload-builder.py': 'bca29ef7f3e2949d73e9860e83c4a095393bfb1f483d234602c83b5557adf0e7',
    'candidate-verify.py': 'a85b1f473d42300b7a9077bdaa31301a57e820a7abf7b4a08709311a88be8fa5',
    'header-verify.sh': 'a27b5d98712cc4ea8c2f1e82bcd1785ebeca9941bb59c316c95489badcd9ddf1',
    'stage-exitrd.sh': '6adce276d7bcc1cc13946196a5b17f349abee1ae7447e604f900cfcf6fda87d6',
    'module-setup.sh': '35dfcc37622b185d308e5d1f4a6cb5cb6b5b11095daa9a8df18cb3d80ff06c25',
}
# The two published updaters at 02238d8 and f8f745e installed identical components.
F8_EXITRD_HASHES = {**R36_EXITRD_HASHES,
                    'candidate-verify.py': '8cff99c547c6151c52d42a0e40eb455386d45824d28d9e7ca90e386504449b59'}
# Exact installed R6 inventory from commit 93b1228e1a1ea15dacc95c6b5148e45110fe71d0.
PREVIOUS_EXITRD_HASHES = {
    'payload-builder.py': 'e7bd294f143f3b65123ccd77929cd71dafe27d2c02ac5442be966e189e10a137',
    'candidate-verify.py': 'c42acca4120cd4f947299ff44c36ab66fadf0d19a12f0e78d895616ee7c6670e',
    'header-verify.sh': '6df89797893455c1bac645773e8c3c25e2e2d2300b898a252e72f00fdba1e2fc',
    'stage-exitrd.sh': '47b82b7d68559e4766915833d1b3cb9e349694f9dceb1bfab46810b3d104439a',
    'module-setup.sh': '98ef51a2d1c99a4bf096ea883e01115da0011159646f8e4cb4352f07f057164d',
}
OLD_EXITRD_HASHES = {
    'payload-builder.py': '4b6e9473a12319f36edf2ffff75a495793bbd0845804edf514ce2ac9c736b8cd',
    'candidate-verify.py': '3af341d46416a750cda3b91f87a93c51a92251c4be382938244774274acbb9b5',
    'header-verify.sh': '6df89797893455c1bac645773e8c3c25e2e2d2300b898a252e72f00fdba1e2fc',
    'module-setup.sh': '98ef51a2d1c99a4bf096ea883e01115da0011159646f8e4cb4352f07f057164d',
    'stage-exitrd.sh': '47b82b7d68559e4766915833d1b3cb9e349694f9dceb1bfab46810b3d104439a',
}
DS_TARGETS = {
    'common.sh': core.COMMON,
    '99-datashur-maint.conf': Path('/etc/dracut.conf.d/99-datashur-maint.conf'),
    'module-setup.sh': Path('/usr/lib/dracut/modules.d/99datashur-maint/module-setup.sh'),
    'datashur-maint': Path('/usr/local/sbin/datashur-maint'),
}
BACKUP_ROOT = Path('/var/lib/v56-maint-r6')
ARCHIVE_ROOT = Path('/var/lib/v56-maint-r6-archive')
RETAINED_MANIFEST = '.v56-r6-archived-manifest'
PROC = Path('/proc')
GATE = b'#!/bin/bash\nprintf "V56: code migration incomplete; run the recorded rollback before building.\\n" >&2\nexit 1\n'
PENDING = {'prepared', 'applying', 'rolling-back'}
STATES = PENDING | {'applied', 'rolled-back', 'cancelled'}
MAX_BACKUP = 4 * 1024 * 1024
PREVIOUS_PROFILE_PAIRS = {('original-v56', 'original-r4'), ('reviewed-public', 'original-r4'),
                          ('original-v56', 'previous-r6'), ('reviewed-public', 'previous-r6'),
                          ('reviewed-r6', 'previous-r6')}
# Each trial installer can add its exitrd to any supported maintenance profile.
R36_TRIAL_PROFILES = ('original-v56', 'reviewed-public', 'reviewed-r6', 'published-r36')
R36_PROFILE_PAIRS = PREVIOUS_PROFILE_PAIRS | {(name, 'published-r36') for name in R36_TRIAL_PROFILES}
F8_TRIAL_PROFILES = (*R36_TRIAL_PROFILES, 'published-f8f745e')
F8_PROFILE_PAIRS = R36_PROFILE_PAIRS | {(name, 'published-f8f745e') for name in F8_TRIAL_PROFILES}
TRIAL_PROFILES = (*F8_TRIAL_PROFILES, 'reviewed-r6-hardened')
# Earlier hardened maintenance tools shipped with the complete F8 exitrd.
PRIOR_HARDENED_PAIRS = F8_PROFILE_PAIRS | {('reviewed-r6-hardened', 'published-f8f745e')}
PROFILE_PAIRS = PRIOR_HARDENED_PAIRS | {(name, 'fixed') for name in TRIAL_PROFILES}


def need(condition, message):
    if not condition:
        raise core.IntegrationError(message)


def gate_paths():
    return (DS_TARGETS['datashur-maint'], DS_TARGETS['module-setup.sh'], core.MOD / 'module-setup.sh')


def desired(identifiers):
    need(set(DATASHUR_FILES) == set(DS_TARGETS), 'Incomplete maintenance source delivery.')
    result = {}
    for name, source in DATASHUR_FILES.items():
        if name == 'common.sh':
            for key, value in identifiers.items():
                marker = '<' + key + '>'
                need(source.count(marker) == 1, 'Invalid UUID template.')
                source = source.replace(marker, value)
        result[DS_TARGETS[name]] = source.encode()
    normalized, retained = core.normalize_common(result[core.COMMON])
    need(retained == identifiers, 'UUID values were not preserved.')
    result.update(core.targets())
    return result


def auto_state():
    if not os.path.lexists(core.AUTO):
        return False
    need(core.trusted_bytes(core.AUTO) == core.AUTO_CONFIG, 'Unknown automatic inclusion configuration.')
    return True


def identify_datashur(data):
    normalized, identifiers = core.normalize_common(data[core.COMMON])
    files = {str(p): core.sha(data[p]) for p in DS_TARGETS.values() if p != core.COMMON}
    matches = [p['name'] for p in core.BASELINE_PROFILES
               if p['common_sha256'] == core.sha(normalized) and p['files'] == files]
    need(len(matches) == 1 and matches[0] in TRIAL_PROFILES,
         'Backup maintenance sources do not match one reviewed profile.')
    return matches[0], identifiers


def identify_exitrd(data):
    targets = core.targets()
    if all(data[p] == b for p, b in targets.items()):
        return 'fixed'
    hashes = {p.name: core.sha(data[p]) for p in targets}
    if hashes == F8_EXITRD_HASHES:
        return 'published-f8f745e'
    if hashes == R36_EXITRD_HASHES:
        return 'published-r36'
    if hashes == PREVIOUS_EXITRD_HASHES:
        return 'previous-r6'
    need(hashes == OLD_EXITRD_HASHES, 'Exitrd sources are unknown or mixed.')
    return 'original-r4'


def previous_target_hashes(identifiers):
    source = PREVIOUS_COMMON
    for key, value in identifiers.items():
        marker = '<' + key + '>'
        need(source.count(marker) == 1, 'Incomplete historical R6 UUID template.')
        source = source.replace(marker, value)
    normalized, retained = core.normalize_common(source.encode())
    profiles = [p for p in core.BASELINE_PROFILES if p['name'] == 'reviewed-r6']
    need(len(profiles) == 1 and retained == identifiers
         and core.sha(normalized) == profiles[0]['common_sha256'], 'Historical R6 profile differs.')
    hashes = {Path(path): value for path, value in profiles[0]['files'].items()}
    hashes[core.COMMON] = core.sha(source.encode())
    hashes.update({p: PREVIOUS_EXITRD_HASHES[p.name] for p in core.targets()})
    need(set(hashes) == set(DS_TARGETS.values()) | set(core.targets()), 'Incomplete historical R6 inventory.')
    return hashes


def backup_delivery(record, identifiers=None):
    if identifiers is None:
        saved_common = base64.b64decode(record['files'][str(core.COMMON)]['old'], validate=True)
        _, identifiers = core.normalize_common(saved_common)
    hashes = {Path(path): item['new_sha256'] for path, item in record['files'].items()}
    current = {p: core.sha(data) for p, data in desired(identifiers).items()}
    if hashes == current:
        return 'current'
    published_exitrd = {'published-r36': R36_EXITRD_HASHES, 'published-f8f745e': F8_EXITRD_HASHES,
                        'reviewed-r6-hardened': F8_EXITRD_HASHES}
    for profile in core.BASELINE_PROFILES:
        name = profile['name']
        if name in published_exitrd:
            # These deliveries instantiate the same installation-specific common.sh.
            published = {Path(p): value for p, value in profile['files'].items()}
            published[core.COMMON] = current[core.COMMON]
            published.update({p: published_exitrd[name][p.name] for p in core.targets()})
            if hashes == published:
                return name
    need(hashes == previous_target_hashes(identifiers),
         'Backup targets do not match one complete current or historical R6 delivery.')
    return 'previous-r6'


def require_private(path, directory=False):
    core.trusted_parents(path)
    info = path.lstat()
    need((stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
         and info.st_uid == 0 and not info.st_mode & 0o077
         and (directory or info.st_nlink == 1), f'Backup is not root-private: {path}.')


def process_fields(pid):
    # The parenthesized process name is arbitrary bytes; numeric fields are ASCII.
    fields = (PROC / str(pid) / 'stat').read_bytes().rsplit(b') ', 1)[-1].split()
    need(len(fields) >= 20 and fields[1].isdigit() and fields[19].isdigit(),
         'Cannot inspect the process ancestry.')
    return fields


def process_identity(pid):
    fields = process_fields(pid)
    return int(fields[1]), fields[19].decode('ascii')


def ancestors():
    result = {}
    pid = os.getpid()
    while pid:
        need(pid not in result and len(result) < 4096, 'Invalid process ancestry.')
        try:
            parent, started = process_identity(pid)
        except (FileNotFoundError, ProcessLookupError):
            need(bool(result), 'Cannot inspect this process.')
            break  # An ancestor exited; do not exempt a replacement process.
        result[pid] = started
        pid = parent
    return result


def command_names(argv, comm):
    """Inspect executable/script operands, not arbitrary filename arguments."""
    words = [word.decode('utf-8', 'replace') for word in argv if word]
    result = [comm]
    while words:
        command, args = os.path.basename(words[0]), words[1:]
        result.append(command)
        if command == 'sudo':
            with_value = {'-u', '-g', '-h', '-p', '-C', '-T', '-r', '-t', '-U', '--user', '--group'}
        elif re.fullmatch(r'(?:python[0-9.]*|bash|dash|sh)', command):
            with_value = {'-W', '-X'} if command.startswith('python') else {'-O', '-o'}
        else:
            break
        while args and args[0].startswith('-'):
            option = args.pop(0)
            if option in {'-c', '-m'}:
                return result
            if option == '--':
                break
            if option in with_value and args:
                args.pop(0)
        if command != 'sudo':
            if args:
                result.append(os.path.basename(args[0]))
            break
        words = args
    return result


def workspace_idle():
    core.trusted_parents(core.RAM / 'placeholder')
    if os.path.lexists(core.RAM):
        need(core.RAM.is_dir() and not core.RAM.is_symlink() and not any(core.RAM.iterdir()),
             'Maintenance workspace is populated; finish the previous operation first.')
    for line in (PROC / 'self/mountinfo').read_text().splitlines():
        fields = line.split()
        need(len(fields) >= 6, 'Cannot inspect mount state.')
        point = re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), fields[4])
        need(point != str(core.RAM) and not point.startswith(str(core.RAM) + '/'),
             'Maintenance workspace is mounted; finish the previous operation first.')


def own_sudo_wrapper(process, argv, comm, invocation):
    words = [word for word in argv if word]
    if (comm != 'sudo' or not words or os.path.basename(words[0]) != b'sudo'
            or len(words) <= len(invocation)
            or Path(os.readlink(process / 'exe')).name != 'sudo'):
        return False
    command = words[-len(invocation):]
    return (os.path.basename(command[0]) == os.path.basename(invocation[0])
            and command[1:] == invocation[1:])


def processes_idle():
    busy = re.compile(r'^(?:dracut(?:[-.].*)?|qubes-dom0-update|dnf(?:[0-9]+|-3)?|yum|rpm|kernel-install|'
                      r'datashur-maint|(?:v56-)?exitrd(?:-(?:integration-)?r[456]|-auto|-next)?\.py|v56-maint-r6\.py)$')
    own = ancestors()
    invocation = [word for word in (PROC / str(os.getpid()) / 'cmdline').read_bytes().split(b'\0') if word]
    need(bool(invocation), 'Cannot inspect this updater invocation.')
    for process in PROC.iterdir():
        if not process.name.isdigit():
            continue
        try:
            argv = (process / 'cmdline').read_bytes().split(b'\0')
            comm = (process / 'comm').read_bytes().decode('utf-8', 'replace').strip()
            if int(process.name) in own and process_identity(int(process.name))[1] == own[int(process.name)]:
                if int(process.name) == os.getpid() or own_sudo_wrapper(process, argv, comm, invocation):
                    continue
            names = command_names(argv, comm)
            if any(busy.fullmatch(name) for name in names) and process_fields(int(process.name))[0] == b'Z':
                continue  # Exited processes cannot write; do not wait for their parent to reap.
        except (FileNotFoundError, ProcessLookupError):
            continue
        need(not any(busy.fullmatch(name) for name in names),
             f'An update/build process is active (PID {process.name}); wait for it to finish.')


def idle():
    workspace_idle()
    processes_idle()


def backup_path(path, *, archived=False):
    path = Path(path)
    root = ARCHIVE_ROOT if archived else BACKUP_ROOT
    need(path.is_absolute() and path.parent == root and
         re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,100}', path.name) is not None,
         f'Backup must be a direct child of {root}.')
    core.trusted_parents(path)
    return path


def active_records(*, durable=False):
    if not os.path.lexists(BACKUP_ROOT):
        return {}
    require_private(BACKUP_ROOT, directory=True)
    records = {}
    for path in BACKUP_ROOT.iterdir():
        record = load_backup(path)
        if durable and record is None and os.path.lexists(path / RETAINED_MANIFEST):
            # An in-place archive may have renamed the manifest without yet
            # syncing this directory. Complete that step before a new transaction.
            record = load_backup(path, retained=True)
            need(record is not None and record['state'] in {'rolled-back', 'cancelled'},
                 f'Expected a terminal migration record in the retained archive: {path}.')
        if durable and record is not None and record['state'] not in PENDING:
            core.fsync_dir(path)
        historical = record is not None and record['state'] == 'applied' and backup_delivery(record) != 'current'
        if record is not None and record['state'] not in {'rolled-back', 'cancelled'} and not historical:
            records[path] = record
    return records


def check_pending(*, durable=False):
    records = active_records(durable=durable)
    need(len(records) <= 1, 'Multiple active migration records: refusing to select one automatically.')
    for path, record in records.items():
        need(record['state'] not in PENDING, f'Interrupted migration: run rollback {path}.')
    return records


def check_exitrd_inventory():
    expected = set(core.targets())
    for directory in (core.LIB, core.MOD):
        core.trusted_parents(directory / 'placeholder')
        need(not directory.exists() or set(directory.iterdir()) <= expected,
             f'Unexpected files in directory: {directory}.')


def snapshot():
    check_exitrd_inventory()
    old = {p: core.trusted_bytes(p) for p in (*DS_TARGETS.values(), *core.targets())}
    profile, identifiers = core.check_host_sources(old)
    # Honor an owner edit during the host queries before publishing a journal.
    need(all(core.trusted_bytes(p) == data for p, data in old.items()),
         'Installed sources changed during the host check.')
    exitrd = identify_exitrd(old)
    need((profile, exitrd) in PROFILE_PAIRS, 'The nine installed sources mix different reviewed versions.')
    new = desired(identifiers)
    modes = {p: stat.S_IMODE(p.lstat().st_mode) for p in old}
    need(all(not mode & 0o7022 for mode in modes.values()), 'Unsafe source file modes.')
    need(modes[DS_TARGETS['datashur-maint']] & 0o111, 'Installed datashur-maint is not executable.')
    return profile, exitrd, identifiers, old, new, modes, auto_state()


def require_writable_replacement(path, staging):
    need(core.mount_identity(path) == core.mount_identity(path.parent, directory=True),
         f'Cannot replace a file mount point: {path}.')
    for directory in {staging, path.parent}:
        need(not os.statvfs(directory).f_flag & os.ST_RDONLY,
             f'Read-write mount required: {directory} is read-only.')
        need(os.access(directory, os.W_OK | os.X_OK, effective_ids=True),
             f'Cannot create or rename entries in {directory}.')
        core.require_replaceable_inode(directory)
    need(not os.statvfs(path).f_flag & os.ST_RDONLY,
         f'Read-write mount required: {path} is read-only.')
    core.require_replaceable_inode(path)


def require_exchange_support(directory):
    # Test the operations on the source mount before closing any gate. A
    # SIGKILL here can leave only an inert private directory outside the
    # exact component inventory, containing up to two empty probe files.
    with tempfile.TemporaryDirectory(prefix='.v56-r6-probe-', dir=directory) as work:
        left, right = Path(work) / 'left', Path(work) / 'right'
        left.touch(mode=0o600, exist_ok=False)
        right.touch(mode=0o600, exist_ok=False)
        try:
            core.rename_atomic(left, right, 2)  # RENAME_EXCHANGE
        except (OSError, core.IntegrationError) as exc:
            raise core.IntegrationError(f'Cannot exchange files on {directory}: {exc}.') from exc
        with right.open('rb') as probe:
            try:
                fcntl.fcntl(probe.fileno(), fcntl.F_SETLEASE, fcntl.F_RDLCK)
            except OSError as exc:
                raise core.IntegrationError(f'Cannot obtain a read lease on {directory}: {exc}.') from exc


def preflight_update(old, new, active, *, probe_exchange=False):
    if old == new:
        return
    if active:
        path = next(iter(active))
        raise core.IntegrationError(f'An earlier update is still active; run rollback {path} before starting another.')
    directories = set()
    for path in new:
        if path in gate_paths() or old[path] != new[path]:
            staging = core.staging_directory(path)
            require_writable_replacement(path, staging)
            directories.add(staging)
    if probe_exchange:
        for directory in sorted(directories):
            require_exchange_support(directory)


def check():
    need(os.geteuid() == 0, 'Run with sudo in the intended dom0.')
    active = check_pending()
    profile, exitrd, identifiers, old, new, modes, auto = snapshot()
    preflight_update(old, new, active)
    return {'profile': profile, 'exitrd': exitrd, 'automatic_inclusion': auto,
            'state': 'current' if old == new else 'upgrade-available', 'files_changed': False}


class SourceChanged(core.IntegrationError):
    """Stop the transaction without undoing a concurrent source change."""


class ApplyPublications(ExitStack):
    """Pin each staged inode through this apply and its automatic recovery."""

    def __init__(self):
        super().__init__()
        self.files = {}

    def exchange(self, staged, path, data):
        pin = self.enter_context(staged.open('rb'))
        info = os.fstat(pin.fileno())
        try:
            core.rename_atomic(staged, path, 2)
        finally:
            # Even an interrupt at syscall return cannot hide a completed
            # exchange. Its private name now holds the displaced inode.
            if not os.path.samestat(info, staged.lstat()):
                self.files[path] = (info, data)


def exchange_slot(path, backup):
    # The source and its root-private exchange directory share a mount. Derive
    # the recovery location from the existing journal without changing its schema.
    key = core.sha(os.fsencode(backup) + b'\0' + os.fsencode(path))
    return core.staging_parent(path) / ('.v56-r6-exchange-' + key)


def release_displaced(path, saved, mode, digest, expected_inode=None):
    # A writer can keep the old inode open across the exchange and finish a
    # save later. Take a read lease before checking its bytes and unlinking.
    recovery = (f'Conflicting file retained at {saved} (live path {path}). After writers finish, '
                'move the retained file to a safe location, preserve any separate live edit, '
                'and reconcile the live source before retrying rollback.')
    try:
        fd = os.open(saved, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_RDLCK)
            info = os.fstat(fd)
            if ((expected_inode is not None and info.st_ino != expected_inode)
                    or core.sha(core.trusted_bytes(saved)) != digest or stat.S_IMODE(info.st_mode) != mode):
                raise SourceChanged(recovery)
            saved.unlink()
        finally:
            os.close(fd)
    except SourceChanged:
        raise
    except (OSError, core.IntegrationError) as exc:
        raise SourceChanged(f'{recovery} {exc}') from exc


def finish_exchange(path, slot, mode):
    require_private(slot, directory=True)
    filesystem = core.mount_identity(slot.parent, directory=True)
    need(core.mount_identity(slot, directory=True) == filesystem, f'Exchange directory is a mount point: {slot}.')
    entries = list(slot.iterdir())
    need(len(entries) <= 1, f'Unexpected contents in exchange directory: {slot}.')
    if entries:
        saved, = entries
        need(core.mount_identity(saved) == filesystem, f'Exchange entry is a mount point: {saved}.')
        if saved.name == 'preparing':
            saved.unlink()  # No exchange can use this unpublished staging name.
        else:
            match = re.fullmatch(r'([1-9][0-9]*)-([0-9a-f]{64})(?:-([1-9][0-9]*))?', saved.name)
            need(match is not None, f'Unrecognized exchange entry: {saved}.')
            if saved.lstat().st_ino == int(match[1]):
                saved.unlink()  # Still our staged inode; no exchange took place.
            else:
                # The exchange happened. Sync both names before releasing the
                # displaced inode, including when recovering after SIGKILL.
                need(core.mount_identity(path) == filesystem, f'Live source is on another mount: {path}.')
                core.fsync_publication(path, slot)
                release_displaced(path, saved, mode, match[2], int(match[3]) if match[3] else None)
        core.fsync_dir(slot)
    slot.rmdir()
    core.fsync_dir(slot.parent)


def replace_file(path, data, mode, *, expected=None, backup=None, publications=None):
    core.trusted_parents(path)
    staging = core.staging_directory(path)
    if expected is not None:
        slot = exchange_slot(path, backup)
        slot.mkdir(mode=0o700)
        core.fsync_dir(staging)
        preparing = slot / 'preparing'
        with preparing.open('xb') as out:
            os.fchmod(out.fileno(), mode)
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
            inode = os.fstat(out.fileno()).st_ino
        claim = publications.files.get(path) if publications is not None else None
        current = core.trusted_bytes(path)
        info = path.lstat()
        if current != expected or stat.S_IMODE(info.st_mode) != mode or (claim and not os.path.samestat(info, claim[0])):
            finish_exchange(path, slot, mode)
            raise SourceChanged(f'Later change at {path}; refusing to overwrite it.')
        # If this apply owns the live file, recovery must also recognize a
        # different displaced inode with identical bytes after an interrupt.
        suffix = f'-{claim[0].st_ino}' if claim else ''
        saved = slot / f'{inode}-{core.sha(expected)}{suffix}'
        preparing.rename(saved)
        core.fsync_dir(slot)
        if publications is None:
            core.rename_atomic(saved, path, 2)
        else:
            publications.exchange(saved, path, data)
        finish_exchange(path, slot, mode)
        return
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(prefix='.v56-r6-', dir=staging, delete=False) as out:
            temporary = Path(out.name)
            os.fchmod(out.fileno(), mode)
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(temporary, path)
        temporary = None
        core.fsync_publication(path, staging)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def write_record(path, record):
    data = (json.dumps(record, indent=2, sort_keys=True) + '\n').encode()
    need(len(data) <= MAX_BACKUP, 'Backup exceeds the permitted size.')
    destination = path / 'manifest.json'
    if destination.exists():
        require_private(destination)
    replace_file(destination, data, 0o600)


def load_backup(path, *, archived=False, retained=False):
    path = backup_path(path, archived=archived)
    require_private(path, directory=True)
    # Old private staging files may remain alongside the selected manifest.
    for entry in path.iterdir():
        need(entry.name == 'manifest.json' or re.fullmatch(r'\.v56-r6-[A-Za-z0-9_-]+', entry.name),
             'Unexpected backup contents.')
        require_private(entry)
    manifest = path / (RETAINED_MANIFEST if retained else 'manifest.json')
    if not manifest.exists():
        # Unpublished and archived-in-place directories are inert in the active scan.
        return None
    require_private(manifest)
    record = json.loads(core.trusted_bytes(manifest, limit=MAX_BACKUP))
    need(isinstance(record, dict) and set(record) == {'schema', 'state', 'root_uuid', 'auto', 'files'}
         and type(record['schema']) is int and record['schema'] == 1
         and isinstance(record['state'], str) and record['state'] in STATES and type(record['auto']) is bool
         and isinstance(record['files'], dict), 'Invalid backup schema.')
    paths = set(DS_TARGETS.values()) | set(core.targets())
    need(set(record['files']) == {str(p) for p in paths}, 'Unexpected backup targets.')
    data = {}
    for name, item in record['files'].items():
        need(isinstance(item, dict) and set(item) == {'old', 'mode', 'new_sha256'}
             and isinstance(item['old'], str) and type(item['mode']) is int
             and 0 <= item['mode'] <= 0o777 and not item['mode'] & 0o022
             and isinstance(item['new_sha256'], str) and re.fullmatch(r'[a-f0-9]{64}', item['new_sha256']),
             'Invalid backup file record.')
        data[Path(name)] = base64.b64decode(item['old'], validate=True)
        need(len(data[Path(name)]) <= 2 * 1024 * 1024, 'Oversized backup source.')
    profile, identifiers = identify_datashur(data)
    pair = (profile, identify_exitrd(data))
    need(pair in PROFILE_PAIRS, 'The backup mixes different reviewed versions.')
    need(record['root_uuid'] == identifiers['DS_ROOT_UUID'], 'Backup root identity differs.')
    delivery = backup_delivery(record, identifiers)
    need(delivery != 'reviewed-r6-hardened' or pair in PRIOR_HARDENED_PAIRS,
         'Earlier hardened backup contains an unsupported original inventory.')
    need(delivery != 'published-f8f745e' or pair in F8_PROFILE_PAIRS,
         'Published f8f745e backup contains an unsupported original inventory.')
    need(delivery != 'published-r36' or pair in R36_PROFILE_PAIRS,
         'Published R36 backup contains an unsupported original inventory.')
    need(delivery != 'previous-r6' or pair in PREVIOUS_PROFILE_PAIRS,
         'Historical R6 backup contains an unsupported original inventory.')
    return record


def restore(path, *, publications=None):
    # Recovery restores code only. A completed old prepare may have left its
    # RAM workspace mounted/populated; preserve it so the restored CLI can finish.
    processes_idle()
    need(not any(other != path for other in active_records(durable=True)),
         'Another migration record is active; refusing this rollback selection.')
    record = load_backup(path)
    if record is None:
        need(not os.path.lexists(path / RETAINED_MANIFEST),
             f'Journal already archived in place: {path / RETAINED_MANIFEST}.')
        print('BACKUP_NOT_PUBLISHED; no code restoration was authorized or performed.')
        return
    need(core.query(['findmnt', '-nro', 'UUID', '-M', '/']) == record['root_uuid'],
         'The backup belongs to a different root filesystem.')
    if record['state'] in {'prepared', 'cancelled'}:
        # Source writes require a durable applying record. A prepared record
        # can therefore be cancelled without undoing later owner changes.
        if record['state'] == 'prepared':
            record['state'] = 'cancelled'
            write_record(path, record)
            print('CODE_UPDATE_CANCELLED; no source writes were authorized; current files were preserved.')
        else:
            core.fsync_dir(path)
            print('CODE_ALREADY_CANCELLED; current files were preserved.')
        return
    need(auto_state() == record['auto'], 'Automatic inclusion changed since the backup.')
    old = {Path(p): base64.b64decode(item['old'], validate=True) for p, item in record['files'].items()}
    for target in old:
        slot = exchange_slot(target, path)
        if os.path.lexists(slot):
            need(record['state'] in {'applying', 'rolling-back'}, f'Unexpected exchange directory: {slot}.')
            core.staging_directory(target)
            finish_exchange(target, slot, record['files'][str(target)]['mode'])
    def matches_backup(p):
        return core.trusted_bytes(p) == old[p] and stat.S_IMODE(p.lstat().st_mode) == record['files'][str(p)]['mode']

    if record['state'] == 'rolled-back':
        need(all(matches_backup(p) for p in old), 'This rollback already finished; current sources no longer match it.')
        core.fsync_dir(path)
        print('CODE_ALREADY_ROLLED_BACK; no sources or backup records changed.')
        return
    # Complete global preflight: never overwrite an owner's subsequent changes.
    # A running apply knows exactly which source inodes it published. An
    # explicit rollback after a restart has only the reviewed journal.
    owned = old if publications is None else publications.files
    current_data = {}
    for p, b in old.items():
        item = record['files'][str(p)]
        current = core.trusted_bytes(p)
        current_data[p] = current
        info = p.lstat()
        if publications is None:
            matches = current == b or core.sha(current) == item['new_sha256'] or (p in gate_paths() and current == GATE)
        elif p in owned:
            published_inode, published_data = owned[p]
            matches = os.path.samestat(info, published_inode) and current == published_data
        else:
            matches = current == b
        need(matches, f'Later change at {p}; refusing to overwrite it.')
        need(stat.S_IMODE(info.st_mode) == item['mode'], f'Permissions changed at {p}.')
    gates = [p for p in gate_paths() if p in owned]
    writes = [p for p in owned if p in gates or current_data[p] != old[p]]
    directories = set()
    for p in writes:
        try:
            staging = core.staging_directory(p)
        except core.StagingMountMismatch as exc:
            retry = shlex.join(['sudo', 'python3', '-I', str(Path(__file__).resolve()), 'rollback', str(path)])
            raise core.IntegrationError(
                f'{exc} Rollback stopped before changing sources or the backup record. '
                f'Restore the original component files at {p.parent} on the same writable mount as '
                f'{p.parent.parent}. See README.md before removing a bind mount. '
                'Use a saved older updater only if it supports both the backup and the mount layout.\n'
                f'Retry: {retry}') from exc
        require_writable_replacement(p, staging)
        directories.add(staging)
    for directory in sorted(directories):
        require_exchange_support(directory)
    record['state'] = 'rolling-back'
    write_record(path, record)
    for p in gates:
        replace_file(p, GATE, record['files'][str(p)]['mode'], expected=current_data[p], backup=path,
                     publications=publications)
        current_data[p] = GATE
    processes_idle()  # Catch an old CLI that entered before its gate; preserve RAM.
    for p in ordered(old):
        if p == gate_paths()[1]:
            sync_source_directories(old)
            # Even a file that already matched the backup can change during recovery.
            for source in old.keys() - gates:
                need(matches_backup(source), f'Later change at {source}; reconcile it before reopening gates.')
        if p in owned and current_data[p] != old[p]:
            replace_file(p, old[p], record['files'][str(p)]['mode'], expected=current_data[p], backup=path,
                         publications=publications)
    need(all(matches_backup(p) for p in old), 'Restored sources did not verify.')
    need(auto_state() == record['auto'], 'Automatic inclusion changed during rollback.')
    record['state'] = 'rolled-back'
    write_record(path, record)
    print('CODE_ROLLBACK_VERIFIED; boot images and the current RAM environment were not changed.')


def ordered(data):
    cli, *modules = gate_paths()
    last = (*modules, cli)
    return [p for p in data if p not in last] + [p for p in last if p in data]


def sync_source_directories(data):
    # Matching files may survive an interrupted rename whose directory sync
    # did not finish. Persist dependencies before reopening the first gate.
    directories = {p.parent for p in data}
    directories.update(directory.parent for directory in tuple(directories))
    for directory in sorted(directories):
        core.fsync_dir(directory)


def apply(path=None):
    need(os.geteuid() == 0, 'Run with sudo in the intended dom0.')
    with core.acquired_locks(), ApplyPublications() as publications:
        active = check_pending(durable=True)
        idle()
        profile, exitrd, identifiers, old, new, modes, auto = snapshot()
        preflight_update(old, new, active, probe_exchange=True)
        if old == new:
            print('CODE_ALREADY_CURRENT; no sources changed.')
            return
        core.trusted_parents(BACKUP_ROOT / 'placeholder')
        if not BACKUP_ROOT.exists():
            BACKUP_ROOT.mkdir(mode=0o700)
        require_private(BACKUP_ROOT, directory=True)
        core.fsync_dir(BACKUP_ROOT.parent)
        if path is None:
            stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ-')
            path = Path(tempfile.mkdtemp(prefix=stamp, dir=BACKUP_ROOT))
        else:
            path = backup_path(path)
            path.mkdir(mode=0o700)
        core.fsync_dir(BACKUP_ROOT)
        record = {'schema': 1, 'state': 'prepared', 'root_uuid': identifiers['DS_ROOT_UUID'], 'auto': auto,
                  'files': {str(p): {'old': base64.b64encode(b).decode(), 'mode': modes[p],
                                    'new_sha256': core.sha(new[p])} for p, b in old.items()}}
        write_record(path, record)
        need(load_backup(path) == record, 'The durable original-code backup did not verify.')
        print(f'CODE_BACKUP_VERIFIED: {path}', flush=True)
        command = shlex.join(['sudo', 'python3', '-I', str(Path(__file__).resolve()),
                              'rollback', str(path)])
        print(f'RECOVERY: {command}', flush=True)
        try:
            need(all(core.trusted_bytes(p) == b and stat.S_IMODE(p.lstat().st_mode) == modes[p]
                     for p,b in old.items()) and auto_state() == auto,
                 'Installed state changed while saving the backup.')
            idle()
            for target in old:
                slot = exchange_slot(target, path)
                need(not os.path.lexists(slot), f'Unexpected exchange directory: {slot}.')
            record['state'] = 'applying'
            write_record(path, record)
            for p in gate_paths():
                replace_file(p, GATE, modes[p], expected=old[p], backup=path, publications=publications)
            idle()  # All new CLI/build entrants now meet a gate.

            def matches_target(source):
                return (core.trusted_bytes(source) == new[source]
                        and stat.S_IMODE(source.lstat().st_mode) == modes[source])

            for p in ordered(new):
                if p == gate_paths()[1]:
                    sync_source_directories(new)
                    for source in sorted(new.keys() - gate_paths()):
                        need(matches_target(source),
                             f'Source changed at {source}. Reconcile its contents and permissions before recovery.')
                expected = GATE if p in gate_paths() else old[p]
                if expected != new[p]:
                    replace_file(p, new[p], modes[p], expected=expected, backup=path, publications=publications)
            need(core.host_check() == 'reviewed-r6-hardened', 'The updated profile was not recognized.')
            check_exitrd_inventory()
            need(all(matches_target(p) for p in new) and auto_state() == auto, 'Final code verification failed.')
            record['state'] = 'applied'
            write_record(path, record)
        except SourceChanged:
            # Even exact migration output may have been restored by its owner.
            # Leave the journal for explicit recovery rather than undo that edit.
            raise
        except (Exception, KeyboardInterrupt) as migration_error:
            try:
                restore(path, publications=publications)
            except (Exception, KeyboardInterrupt):
                reason = str(migration_error) or type(migration_error).__name__
                print(f'Migration failed: {reason}', file=sys.stderr)
                print('Automatic rollback failed. Preserve and reconcile any reported source conflict '
                      'before using the recorded recovery command.', file=sys.stderr)
                raise
            raise
        print('CODE_UPDATE_VERIFIED; automatic inclusion preserved; no image built or activated.')


def rollback(path):
    need(os.geteuid() == 0, 'Run with sudo in the intended dom0.')
    with core.acquired_locks():
        restore(backup_path(path))


def archive(path):
    """Retain a completed journal outside the manifest scan used by old tools."""
    need(os.geteuid() == 0, 'Run with sudo in the intended dom0.')
    with core.acquired_locks():
        processes_idle()
        path = backup_path(path)
        need(not active_records(durable=True), 'Finish active migrations before archiving a backup.')
        destination = ARCHIVE_ROOT / path.name
        already = not os.path.lexists(path)
        local_manifest = path / RETAINED_MANIFEST
        retained = not already and not os.path.lexists(path / 'manifest.json') and os.path.lexists(local_manifest)
        record = load_backup(destination if already else path, archived=already, retained=retained)
        need(record is not None and record['state'] in {'rolled-back', 'cancelled'},
             'Only a rolled-back or cancelled backup can be archived.')
        need(core.query(['findmnt', '-nro', 'UUID', '-M', '/']) == record['root_uuid'],
             'The backup belongs to a different root filesystem.')
        # The validated terminal journal can outlive the profile it restored.
        # Archiving only moves that journal. restore() checks the live sources.
        if retained:
            core.fsync_dir(path)
            print(f'CODE_BACKUP_ALREADY_ARCHIVED: {local_manifest}; journal contents preserved.')
            return
        core.trusted_parents(ARCHIVE_ROOT / 'placeholder')
        if not ARCHIVE_ROOT.exists():
            ARCHIVE_ROOT.mkdir(mode=0o700)
        require_private(ARCHIVE_ROOT, directory=True)
        core.fsync_dir(ARCHIVE_ROOT.parent)
        core.fsync_dir(destination if already else path)
        if not already:
            try:
                core.rename_no_replace(path, destination)
            except OSError as exc:
                if exc.errno == errno.EBUSY:
                    if core.mount_identity(path, directory=True) == core.mount_identity(path.parent, directory=True):
                        raise
                elif exc.errno != errno.EXDEV:
                    raise
                need(not os.path.lexists(destination), f'Archive destination already exists: {destination}.')
                # Older updaters ignore private staging names when manifest.json
                # is absent. Keep the complete validated journal on its own mount.
                core.rename_no_replace(path / 'manifest.json', local_manifest)
                core.fsync_dir(path)
                print(f'CODE_BACKUP_ARCHIVED: {local_manifest}; journal contents preserved.')
                return
        # Also complete both directory syncs on a retry after the rename.
        core.fsync_dir(ARCHIVE_ROOT)
        core.fsync_dir(BACKUP_ROOT)
        marker = 'CODE_BACKUP_ALREADY_ARCHIVED' if already else 'CODE_BACKUP_ARCHIVED'
        print(f'{marker}: {destination}; journal contents preserved.')


def main():
    args = sys.argv[1:]
    if not (args in (['check'], ['apply']) or len(args) == 2 and args[0] in {'rollback', 'archive'}):
        print('Usage: sudo python3 -I v56-maint-r6.py check | apply | rollback BACKUP | archive BACKUP', file=sys.stderr)
        return 2
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    sys.dont_write_bytecode = True
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    signal.signal(signal.SIGIO, signal.SIG_IGN)  # A lease-break notification is not a request to stop the updater.
    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, lambda _s, _f: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        if args[0] == 'check':
            print(json.dumps(check(), sort_keys=True))
        elif args[0] == 'apply':
            apply()
        elif args[0] == 'rollback':
            rollback(Path(args[1]))
        else:
            archive(Path(args[1]))
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        print(f'LOCAL_UPDATE_STOPPED: {str(exc) or type(exc).__name__}', file=sys.stderr)
        print('Do not start a build while migration is incomplete; use the recorded rollback path.', file=sys.stderr)
        return 130 if isinstance(exc, KeyboardInterrupt) else 1


if __name__ == '__main__':
    raise SystemExit(main())
