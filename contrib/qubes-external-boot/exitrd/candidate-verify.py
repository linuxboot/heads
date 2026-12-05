#!/usr/bin/python3
"""Read-only verification of the exitrd inside one datashur-maint candidate.

Run with /usr/bin/python3 -I. Never unpack the outer initramfs: it contains the
detached LUKS header. Each lsinitrd invocation selects exactly ONE public member
and streams it to memory (dracut 103 otherwise caches the entire decompressed
image). lsinitrd's temporary directory remains in the existing noswap tmpfs.
No shutdown program, copied executable, volume operation or image build runs.
"""

import argparse
from contextlib import contextmanager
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
import time
import types


RAM = Path('/run/datashur-maint')
BUILDER = Path('/usr/local/lib/v56-exitrd/payload-builder.py')
MODULE = Path('/usr/lib/dracut/modules.d/98v56-exitrd')
LSINITRD = Path('/usr/bin/lsinitrd')
PAYLOAD = 'usr/lib/v56-exitrd/payload.cpio'
MANIFEST = 'usr/lib/v56-exitrd/metadata.json'
PAYLOAD_SUM = 'usr/lib/v56-exitrd/payload.sha256'
# dracut-ng/103/dracut-init.sh inst_hook writes /var/lib, not /usr/lib.
HOOK = 'var/lib/dracut/hooks/pre-pivot/98-stage-exitrd.sh'
MODULE_LIST = 'usr/lib/dracut/modules.txt'
MAX_IMAGE = 1024 * 1024 * 1024
MAX_MEMBER = 128 * 1024 * 1024
MEMBERS = {PAYLOAD: MAX_MEMBER, MANIFEST: 2 * 1024 * 1024,
           PAYLOAD_SUM: 256, HOOK: 128 * 1024, MODULE_LIST: 64 * 1024}
EXTERNAL_FIELDS = {'archive_sha256', 'archive_bytes', 'regular_files',
                   'checksums_path', 'symlinks'}
INTERNAL_FIELDS = {'schema', 'purpose', 'kernel', 'dracut', 'packages', 'modules',
                   'source_sha256', 'copied_elf_sha256', 'normalized_permissions',
                   'standard_systemd_conf_sha256', 'providers', 'selinux', 'proof_limit'}
HEX = re.compile(r'[0-9a-f]{64}\Z')


class VerifyError(Exception):
    """Only fixed diagnostics are exposed; never include candidate contents."""


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def identity(info):
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,
            info.st_ctime_ns, info.st_mode, info.st_uid, info.st_gid, info.st_nlink)


def trusted_file(path, limit=MAX_MEMBER, *, no_symlink=False):
    """Read root-controlled system bytes, checking both link and target ancestry."""
    path = Path(path)
    if not path.is_absolute() or '..' in path.parts:
        raise VerifyError('Invalid installed source path')
    resolved = path.resolve(strict=True)
    for candidate in set((path, resolved, *path.parents, *resolved.parents)):
        info = candidate.lstat()
        if info.st_uid != 0:
            raise VerifyError('Installed source is not controlled by root')
        if stat.S_ISLNK(info.st_mode):
            if no_symlink or candidate == resolved:
                raise VerifyError('Symlink in protected installation path')
        elif info.st_mode & 0o022:
            raise VerifyError('Installed source is writable by others')
        if candidate not in (path, resolved) and not (stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)):
            raise VerifyError('Invalid installed source ancestry')
    with resolved.open('rb') as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= limit:
            raise VerifyError('Invalid installed source type or size')
        data = stream.read(limit + 1)
        if len(data) > limit or identity(before) != identity(os.fstat(stream.fileno())):
            raise VerifyError('Installed source changed while reading')
    if identity(before) != identity(resolved.stat()) or path.resolve(strict=True) != resolved:
        raise VerifyError('Installed source was replaced while reading')
    return data


def mount_at(path, mountinfo):
    found = None
    for line in mountinfo.splitlines():
        left, right = line.split(' - ', 1)
        left, right = left.split(), right.split()
        point = Path(re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), left[4]))
        if point == path or point in path.parents:
            if found is None or len(str(point)) >= len(str(found[0])):
                found = point, right[0], set(left[5].split(',')) | set(right[2].split(','))
    return found


def guard_candidate(image, kernel, mountinfo=None):
    if os.geteuid() != 0:
        raise VerifyError('Candidate verification requires root')
    if not re.fullmatch(r'[A-Za-z0-9_.+-]+', kernel):
        raise VerifyError('Invalid kernel version')
    if image != RAM / ('prova-' + kernel + '.img') or not image.is_absolute():
        raise VerifyError('Only the named datashur-maint RAM candidate is accepted')
    for directory in (RAM / 'tmp', RAM, *RAM.parents):
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise VerifyError('Untrusted RAM directory ancestry')
        if directory in (RAM, RAM / 'tmp') and stat.S_IMODE(info.st_mode) != 0o700:
            raise VerifyError('Maintenance RAM directories must have mode 0700')
    rows = Path('/proc/self/mountinfo').read_text() if mountinfo is None else mountinfo
    for directory in (RAM, RAM / 'tmp', image):
        mount = mount_at(directory, rows)
        if not mount or mount[0] != RAM or mount[1] != 'tmpfs' or not {'rw', 'noswap'} <= mount[2]:
            raise VerifyError('Candidate and temporary directory must share dedicated noswap tmpfs')
    info = image.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077
            or info.st_nlink != 1 or not 0 < info.st_size <= MAX_IMAGE):
        raise VerifyError('Candidate must be one private root-owned regular file')
    return info


def hash_fd(fd):
    value, offset = hashlib.sha256(), 0
    while True:
        block = os.pread(fd, 1024 * 1024, offset)
        if not block:
            return value.hexdigest()
        offset += len(block)
        if offset > MAX_IMAGE:
            raise VerifyError('Candidate grew beyond its size limit')
        value.update(block)


@contextmanager
def deferred_spawn_signals():
    """Keep handled signals pending until the caller owns the child handle.

    These CLI programs spawn on the main thread. Temporary Python handlers do
    not block signals in the child: exec resets caught handlers to defaults.
    Ignored/default dispositions are left unchanged, and no preexec_fn is used.
    """
    saved, pending = {}, []
    def defer(signum, frame):
        pending.append((signum, frame))
    try:
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            handler = signal.getsignal(signum)
            if callable(handler):
                saved[signum] = handler
                signal.signal(signum, defer)
        yield
    finally:
        # Spawn has finished. Block only while restoring every handler so an
        # arriving signal cannot interrupt restoration halfway through. This
        # mask is never active during Popen and is not inherited by its child.
        previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, saved)
        try:
            for signum, handler in saved.items():
                signal.signal(signum, handler)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        for signum, frame in pending:
            saved[signum](signum, frame)


def bounded_command(argv, limit, *, pass_fds=(), timeout=180):
    """Bound stdout while reading; do not capture or expose command stderr."""
    env = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LC_ALL': 'C',
           'LANG': 'C', 'HOME': '/', 'TMPDIR': str(RAM / 'tmp')}
    process, selector = None, None
    completed = False
    try:
        with deferred_spawn_signals():
            process = subprocess.Popen(argv, cwd='/', env=env, stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                       pass_fds=pass_fds, start_new_session=True)
        # Selector construction and registration can fail after the child starts.
        # They therefore belong inside the same cleanup scope as the read loop.
        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ)
        output = bytearray()
        deadline = time.monotonic() + timeout
        while selector.get_map():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise VerifyError('Member read timed out')
            for key, _ in selector.select(remaining):
                block = os.read(key.fd, min(65536, limit + 1 - len(output)))
                if not block:
                    selector.unregister(key.fileobj)
                else:
                    output.extend(block)
                    if len(output) > limit:
                        raise VerifyError('Selected member exceeds its size limit')
        remaining = deadline - time.monotonic()
        if remaining <= 0 or process.wait(timeout=remaining) != 0:
            raise VerifyError('Selected member could not be read')
        completed = True
        return bytes(output)
    finally:
        try:
            # Terminate first: even selector.close failure must not skip cleanup.
            if process is not None and not completed:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            try:
                if selector is not None:
                    selector.close()
            finally:
                if process is not None:
                    process.stdout.close()


def extract_member(fd, name):
    if name not in MEMBERS:
        raise VerifyError('Member is outside the public exitrd allowlist')
    return bounded_command([str(LSINITRD), '-f', name, '/proc/self/fd/' + str(fd)],
                           MEMBERS[name], pass_fds=(fd,))


def strict_json(data):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise VerifyError('Duplicate metadata field')
            result[key] = value
        return result
    result = json.loads(data.decode('utf-8'), object_pairs_hook=unique,
                        parse_constant=lambda _: (_ for _ in ()).throw(VerifyError('Invalid metadata number')))
    if not isinstance(result, dict):
        raise VerifyError('Metadata must be an object')
    return result


def current_providers():
    return sorted({str(p.resolve(strict=True)) for base in (Path('/usr/lib64'), Path('/lib64'))
                   for sub in ('', 'tls/', 'x86_64/', 'tls/x86_64/')
                   for name in ('legacy.so', 'fips.so')
                   if (p := base / sub / 'ossl-modules' / name).is_file()})


def verify_payload(builder, payload, manifest_bytes, sum_bytes, kernel, source_reader=trusted_file):
    """Validate public bytes in memory, then compare them with installed sources."""
    digest = sha256(payload)
    if sum_bytes != (digest + '  payload.cpio\n').encode('ascii'):
        raise VerifyError('Outer payload checksum does not match')
    metadata = strict_json(manifest_bytes)
    if set(metadata) != INTERNAL_FIELDS | EXTERNAL_FIELDS:
        raise VerifyError('Unexpected metadata schema fields')
    if (type(metadata['schema']) is not int or metadata['schema'] != 1
            or metadata['purpose'] != 'standard-dracut-shutdown-tools-only'
            or metadata['kernel'] != kernel or metadata['selinux'] != 'Disabled'
            or metadata['modules'] != sorted(builder.MODULES)
            or not isinstance(metadata['dracut'], str)
            or not re.fullmatch(r'dracut 103(?:[-.][A-Za-z0-9_.+-]+)?', metadata['dracut'])
            or metadata['archive_sha256'] != digest
            or type(metadata['archive_bytes']) is not int or metadata['archive_bytes'] != len(payload)
            or metadata['checksums_path'] != builder.CHECKSUMS):
        raise VerifyError('Payload metadata does not match the candidate')
    if not isinstance(metadata['packages'], list) or not metadata['packages'] or any(not isinstance(p, str) or not p for p in metadata['packages']):
        raise VerifyError('Invalid package metadata')
    entries = builder.parse_newc(payload)
    builder.validate_payload(entries)
    for name in (builder.METADATA, builder.CHECKSUMS):
        if name not in entries or not stat.S_ISREG(entries[name].mode):
            raise VerifyError('Payload integrity metadata must be regular files')
    inner = strict_json(entries[builder.METADATA].data)
    if inner != {key: value for key, value in metadata.items() if key not in EXTERNAL_FIELDS}:
        raise VerifyError('Internal and external metadata disagree')
    expected_checksums = ''.join(sha256(entry.data) + '  ' + entry.name + '\n'
                                 for entry in sorted(entries.values(), key=lambda e: e.name)
                                 if stat.S_ISREG(entry.mode) and entry.name != builder.CHECKSUMS).encode('ascii')
    if entries[builder.CHECKSUMS].data != expected_checksums:
        raise VerifyError('Payload checksums are incomplete or do not match')
    if (type(metadata['regular_files']) is not int
            or metadata['regular_files'] != sum(stat.S_ISREG(e.mode) for e in entries.values())
            or metadata['symlinks'] != {n: e.data.decode('ascii') for n, e in entries.items() if stat.S_ISLNK(e.mode)}):
        raise VerifyError('Payload inventory does not match metadata')
    config = entries.get(builder.SYSTEMD_CONFIG)
    if metadata['standard_systemd_conf_sha256'] != (sha256(config.data) if config else None):
        raise VerifyError('Systemd configuration checksum does not match')
    for name in builder.REQUIRED:
        if name != 'shutdown' and not entries[builder.resolve_entry(entries, name)].data.startswith(b'\x7fELF'):
            raise VerifyError('A required tool is not an ELF executable')
    normalized = metadata['normalized_permissions']
    if not isinstance(normalized, list):
        raise VerifyError('Invalid permission normalization metadata')
    seen = set()
    for item in normalized:
        if (not isinstance(item, dict) or set(item) != {'path', 'from', 'to', 'content_sha256'}
                or not isinstance(item['path'], str) or item['path'] in seen
                or item['path'] not in builder.GENERATED_SETUID_MOUNTS
                or item['from'] != '4755' or item['to'] != '0755'
                or item['content_sha256'] != sha256(entries[item['path']].data)
                or stat.S_IMODE(entries[item['path']].mode) != 0o755):
            raise VerifyError('Permission normalization metadata does not match')
        seen.add(item['path'])
    providers = current_providers()
    if metadata['providers'] != providers or not any(Path(p).name == 'legacy.so' for p in providers):
        raise VerifyError('Installed OpenSSL providers differ from the build')
    expected_sources = set(builder.SOURCE_FILES) | set(providers)
    hashes = metadata['source_sha256']
    if not isinstance(hashes, dict) or set(hashes) != expected_sources:
        raise VerifyError('Installed source inventory differs from the build')
    for source, expected in hashes.items():
        if not isinstance(expected, str) or not HEX.fullmatch(expected) or sha256(source_reader(source)) != expected:
            raise VerifyError('Installed source checksum differs from the build')
    # The installed builder compares the four stock scripts and every ELF byte
    # with current host files; it never runs any copied program.
    copied = builder.verify_installed_bytes(entries, hashes)
    if not isinstance(metadata['copied_elf_sha256'], dict) or copied != metadata['copied_elf_sha256']:
        raise VerifyError('Copied ELF inventory differs from installed sources')
    for source, expected in copied.items():
        if sha256(source_reader(source)) != expected:
            raise VerifyError('Installed ELF changed during verification')
    return digest, len(entries)


def load_builder(source):
    module = types.ModuleType('_v56_installed_payload_builder')
    module.__file__ = str(BUILDER)
    sys.modules[module.__name__] = module
    exec(compile(source, str(BUILDER), 'exec'), module.__dict__)
    return module


def verify_candidate(image, kernel):
    initial = guard_candidate(image, kernel)
    trusted = {path: trusted_file(path, no_symlink=True) for path in
               (BUILDER, MODULE / 'module-setup.sh', MODULE / 'stage-exitrd.sh', LSINITRD)}
    builder = load_builder(trusted[BUILDER])
    fd = os.open(image, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        if identity(initial) != identity(os.fstat(fd)):
            raise VerifyError('Candidate was replaced before reading')
        if os.pread(fd, 2, 0) == b'MZ':
            raise VerifyError('UEFI containers are not supported')
        before = hash_fd(fd)
        public = {name: extract_member(fd, name) for name in MEMBERS}
        if public[HOOK] != trusted[MODULE / 'stage-exitrd.sh']:
            raise VerifyError('Embedded boot hook differs from the installed hook')
        modules = public[MODULE_LIST].decode('ascii').splitlines()
        if (not modules or len(modules) != len(set(modules))
                or any(not re.fullmatch(r'[A-Za-z0-9_.+-]+', name) for name in modules)
                or not {'v56-exitrd', 'datashur-maint'} <= set(modules)):
            raise VerifyError('Required outer dracut modules are absent or malformed')
        payload_hash, count = verify_payload(builder, public[PAYLOAD], public[MANIFEST], public[PAYLOAD_SUM], kernel)
        after = hash_fd(fd)
        final = guard_candidate(image, kernel)
        if before != after or identity(initial) != identity(final) or identity(initial) != identity(os.fstat(fd)):
            raise VerifyError('Candidate changed during verification')
        for path, content in trusted.items():
            if trusted_file(path, no_symlink=True) != content:
                raise VerifyError('Verifier installation changed during verification')
        return {'schema': 1, 'status': 'verified', 'kernel': kernel,
                'image_sha256': before, 'payload_sha256': payload_hash,
                'payload_entries': count, 'verification': 'static-only'}
    finally:
        os.close(fd)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True)
    parser.add_argument('--kernel', required=True)
    args = parser.parse_args(argv)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.umask(0o077)
    sys.dont_write_bytecode = True
    def interrupted(signum, frame):
        raise VerifyError('Candidate verification interrupted')
    old_handlers = {sig: signal.signal(sig, interrupted)
                    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        result = verify_candidate(Path(args.image), args.kernel)
    except VerifyError as exc:
        print(json.dumps({'status': 'failed', 'reason': str(exc)}, sort_keys=True), file=sys.stderr)
        return 1
    except Exception:
        # Builder and parser exceptions can contain archive-controlled names.
        # Keep the public failure message fixed rather than leaking such bytes.
        print('{"status":"failed","reason":"candidate exitrd verification failed"}', file=sys.stderr)
        return 1
    finally:
        for sig, handler in old_handlers.items():
            signal.signal(sig, handler)
    print(json.dumps(result, sort_keys=True, separators=(',', ':')))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
