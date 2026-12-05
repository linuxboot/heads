#!/usr/bin/python3
"""Narrow, code-only V56 migration. Generate the standalone delivery first."""
import base64
from datetime import datetime, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import resource
import signal
import stat
import sys
import tempfile

if 'core' not in globals():
    _spec = importlib.util.spec_from_file_location('v56_core', Path(__file__).with_name('integrate.py'))
    core = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(core)

DATASHUR_FILES = {}  # populated by make-local-delivery.py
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
PROC = Path('/proc')
GATE = b'#!/bin/bash\nprintf "V56: code migration incomplete; run the recorded rollback before building.\\n" >&2\nexit 1\n'
PENDING = {'prepared', 'applying', 'rolling-back'}
STATES = PENDING | {'applied', 'rolled-back'}
MAX_BACKUP = 4 * 1024 * 1024
PROFILE_PAIRS = {('original-v56', 'original-r4'), ('reviewed-public', 'original-r4'),
                 # The trial installer adds current exitrd to either old CLI.
                 ('original-v56', 'fixed'), ('reviewed-public', 'fixed'),
                 ('reviewed-r6', 'fixed')}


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
    need(len(matches) == 1 and matches[0] in {'original-v56', 'reviewed-public', 'reviewed-r6'},
         'Backup maintenance sources do not match one reviewed profile.')
    return matches[0], identifiers


def identify_exitrd(data):
    if all(data[p] == b for p, b in core.targets().items()):
        return 'fixed'
    need(all(core.sha(data[p]) == OLD_EXITRD_HASHES[p.name] for p in core.targets()),
         'Exitrd sources are unknown or mixed.')
    return 'original-r4'


def require_private(path, directory=False):
    core.trusted_parents(path)
    info = path.lstat()
    need((stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
         and info.st_uid == 0 and not info.st_mode & 0o077
         and (directory or info.st_nlink == 1), f'Backup is not root-private: {path}.')


def process_identity(pid):
    # The parenthesized process name is arbitrary bytes; numeric fields are ASCII.
    fields = (PROC / str(pid) / 'stat').read_bytes().rsplit(b') ', 1)[-1].split()
    need(len(fields) >= 20 and fields[1].isdigit() and fields[19].isdigit(),
         'Cannot inspect the process ancestry.')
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
    busy = re.compile(r'^(?:dracut(?:[-.].*)?|qubes-dom0-update|dnf(?:[0-9]+)?|yum|rpm|kernel-install|'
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
        except (FileNotFoundError, ProcessLookupError):
            continue
        need(not any(busy.fullmatch(name) for name in names),
             f'An update/build process is active (PID {process.name}); wait for it to finish.')


def idle():
    workspace_idle()
    processes_idle()


def backup_path(path):
    path = Path(path)
    need(path.is_absolute() and path.parent == BACKUP_ROOT and
         re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,100}', path.name) is not None,
         f'Backup must be a direct child of {BACKUP_ROOT}.')
    core.trusted_parents(path)
    return path


def active_records():
    if not os.path.lexists(BACKUP_ROOT):
        return {}
    require_private(BACKUP_ROOT, directory=True)
    records = {}
    for path in BACKUP_ROOT.iterdir():
        record = load_backup(path)
        if record is not None and record['state'] != 'rolled-back':
            records[path] = record
    return records


def check_pending():
    records = active_records()
    need(len(records) <= 1, 'Multiple active migration records: refusing to select one automatically.')
    for path, record in records.items():
        need(record['state'] not in PENDING, f'Interrupted migration: run rollback {path}.')
    return records


def snapshot():
    profile = core.host_check()
    _, identifiers = core.normalize_common(core.trusted_bytes(core.COMMON))
    new = desired(identifiers)
    old = {p: core.trusted_bytes(p) for p in new}
    exitrd = identify_exitrd(old)
    need((profile, exitrd) in PROFILE_PAIRS, 'The nine installed sources mix different reviewed versions.')
    modes = {p: stat.S_IMODE(p.lstat().st_mode) for p in old}
    need(all(not mode & 0o7022 for mode in modes.values()), 'Unsafe source file modes.')
    return profile, exitrd, identifiers, old, new, modes, auto_state()


def check():
    need(os.geteuid() == 0, 'Run with sudo in the intended dom0.')
    check_pending()
    profile, exitrd, identifiers, old, new, modes, auto = snapshot()
    return {'profile': profile, 'exitrd': exitrd, 'automatic_inclusion': auto,
            'state': 'current' if old == new else 'upgrade-available', 'files_changed': False}


def replace_file(path, data, mode):
    core.trusted_parents(path)
    staging = core.staging_directory(path)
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


def load_backup(path):
    path = backup_path(path)
    require_private(path, directory=True)
    # A killed atomic replacement may leave its private staging file. It is
    # never interpreted and must not prevent recovery from the durable record.
    for entry in path.iterdir():
        need(entry.name == 'manifest.json' or re.fullmatch(r'\.v56-r6-[A-Za-z0-9_-]+', entry.name),
             'Unexpected backup contents.')
        require_private(entry)
    if not (path / 'manifest.json').exists():
        # No source write can precede a published and re-read manifest. An
        # empty/staged directory from that earlier boundary is inert.
        return None
    require_private(path / 'manifest.json')
    record = json.loads(core.trusted_bytes(path / 'manifest.json', limit=MAX_BACKUP))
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
    need((profile, identify_exitrd(data)) in PROFILE_PAIRS, 'The backup mixes different reviewed versions.')
    need(record['root_uuid'] == identifiers['DS_ROOT_UUID'], 'Backup root identity differs.')
    new = desired(identifiers)
    need(all(record['files'][str(p)]['new_sha256'] == core.sha(b) for p, b in new.items()),
         'Backup does not belong to this fixed source delivery.')
    return record


def restore(path):
    # Recovery restores code only. A completed old prepare may have left its
    # RAM workspace mounted/populated; preserve it so the restored CLI can finish.
    processes_idle()
    need(not any(other != path for other in active_records()),
         'Another migration record is active; refusing this rollback selection.')
    record = load_backup(path)
    if record is None:
        print('BACKUP_NOT_PUBLISHED; no code restoration was authorized or performed.')
        return
    need(core.query(['findmnt', '-nro', 'UUID', '-M', '/']) == record['root_uuid'],
         'The backup belongs to a different root filesystem.')
    need(auto_state() == record['auto'], 'Automatic inclusion changed since the backup.')
    old = {Path(p): base64.b64decode(item['old'], validate=True) for p, item in record['files'].items()}
    if record['state'] == 'rolled-back':
        need(all(core.trusted_bytes(p) == b and stat.S_IMODE(p.lstat().st_mode) == record['files'][str(p)]['mode']
                 for p, b in old.items()), 'This rollback already finished; current sources no longer match it.')
        print('CODE_ALREADY_ROLLED_BACK; no sources or backup records changed.')
        return
    # Complete global preflight: never overwrite an owner's subsequent changes.
    current_data = {}
    for p, b in old.items():
        item = record['files'][str(p)]
        current = core.trusted_bytes(p)
        current_data[p] = current
        need(current == b or core.sha(current) == item['new_sha256'] or (p in gate_paths() and current == GATE),
             f'Later change at {p}; refusing to overwrite it.')
        need(stat.S_IMODE(p.lstat().st_mode) == item['mode'], f'Permissions changed at {p}.')
    writes = [p for p in old if p in gate_paths() or current_data[p] != old[p]]
    try:
        for p in writes:
            core.staging_directory(p)
    except core.IntegrationError as exc:
        raise core.IntegrationError(
            f'{exc} Rollback stopped before changing sources or the backup record. '
            'For a backup from an older updater, recover with the saved older updater: '
            f'sudo python3 -I /path/to/saved-older-v56-maint-r6.py rollback {path}. '
            'Use its actual saved path and finish recovery before replacing that updater.') from exc
    record['state'] = 'rolling-back'
    write_record(path, record)
    for p in gate_paths():
        replace_file(p, GATE, record['files'][str(p)]['mode'])
    processes_idle()  # Catch an old CLI that entered before its gate; preserve RAM.
    for p in ordered(old):
        if p == gate_paths()[1]:
            sync_source_directories(old)
        if core.trusted_bytes(p) != old[p]:
            replace_file(p, old[p], record['files'][str(p)]['mode'])
    need(all(core.trusted_bytes(p) == b and stat.S_IMODE(p.lstat().st_mode) == record['files'][str(p)]['mode']
             for p, b in old.items()), 'Restored sources did not verify.')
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
    with core.acquired_locks():
        active = check_pending()
        idle()
        profile, exitrd, identifiers, old, new, modes, auto = snapshot()
        if old == new:
            print('CODE_ALREADY_CURRENT; no sources changed.')
            return
        need(not active, 'An earlier update is still active; use its rollback before starting another.')
        writes = [p for p in new if p in gate_paths() or old[p] != new[p]]
        for p in writes:
            core.staging_directory(p)
        core.trusted_parents(BACKUP_ROOT / 'placeholder')
        if not BACKUP_ROOT.exists():
            BACKUP_ROOT.mkdir(mode=0o700)
            core.fsync_dir(BACKUP_ROOT.parent)
        require_private(BACKUP_ROOT, directory=True)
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
        print(f'RECOVERY: sudo python3 -I ~/v56-maint-r6.py rollback {path}', flush=True)
        try:
            need(all(core.trusted_bytes(p) == b and stat.S_IMODE(p.lstat().st_mode) == modes[p]
                     for p,b in old.items()) and auto_state() == auto,
                 'Installed state changed while saving the backup.')
            idle()
            record['state'] = 'applying'
            write_record(path, record)
            for p in gate_paths():
                replace_file(p, GATE, modes[p])
            idle()  # All new CLI/build entrants now meet a gate.
            for p in ordered(new):
                if p == gate_paths()[1]:
                    sync_source_directories(new)
                if core.trusted_bytes(p) != new[p]:
                    replace_file(p, new[p], modes[p])
            need(all(core.trusted_bytes(p) == b and stat.S_IMODE(p.lstat().st_mode) == modes[p]
                     for p,b in new.items()) and auto_state() == auto, 'Final code verification failed.')
            need(core.host_check() == 'reviewed-r6', 'The updated profile was not recognized.')
            record['state'] = 'applied'
            write_record(path, record)
        except (Exception, KeyboardInterrupt):
            restore(path)
            raise
        print('CODE_UPDATE_VERIFIED; automatic inclusion preserved; no image built or activated.')


def rollback(path):
    need(os.geteuid() == 0, 'Run with sudo in the intended dom0.')
    with core.acquired_locks():
        restore(backup_path(path))


def main():
    args = sys.argv[1:]
    if not (args in (['check'], ['apply']) or len(args) == 2 and args[0] == 'rollback'):
        print('Usage: sudo python3 -I v56-maint-r6.py check | apply | rollback BACKUP', file=sys.stderr)
        return 2
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    sys.dont_write_bytecode = True
    for sig in (signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, lambda _s, _f: (_ for _ in ()).throw(KeyboardInterrupt()))
    try:
        if args[0] == 'check':
            print(json.dumps(check(), sort_keys=True))
        elif args[0] == 'apply':
            apply()
        else:
            rollback(Path(args[1]))
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        print(f'LOCAL_UPDATE_STOPPED: {exc}', file=sys.stderr)
        print('Do not start a build while migration is incomplete; use the recorded rollback path.', file=sys.stderr)
        return 130 if isinstance(exc, KeyboardInterrupt) else 1


if __name__ == '__main__':
    raise SystemExit(main())
