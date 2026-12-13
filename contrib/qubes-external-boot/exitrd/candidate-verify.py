#!/usr/bin/python3
"""Read-only verification of the exitrd inside one datashur-maint candidate.

Run with /usr/bin/python3 -I. Never unpack the outer initramfs: it contains the
detached LUKS header. Each lsinitrd invocation selects exactly ONE public member
and streams it to memory (dracut 103 otherwise caches the entire decompressed
image). lsinitrd's temporary directory remains in the existing noswap tmpfs.
No shutdown program, copied executable, volume operation or image build runs.
"""

import argparse
from bisect import bisect_left
import bz2
from contextlib import contextmanager
import ctypes
import hashlib
import io
import json
import lzma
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
import zlib


RAM = Path('/run/datashur-maint')
MAINTENANCE_LOCK = Path('/run/datashur-maint.lock')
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
MAX_OUTER_BYTES = 2 * MAX_IMAGE
BLOCK = 65536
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
    target = resolved.lstat()
    for candidate in set((path, resolved, *path.parents, *resolved.parents)):
        info = target if candidate == resolved else candidate.lstat()
        if info.st_uid != 0:
            raise VerifyError('Installed source is not controlled by root')
        if stat.S_ISLNK(info.st_mode):
            if no_symlink or candidate == resolved:
                raise VerifyError('Symlink in protected installation path')
        elif info.st_mode & 0o022:
            raise VerifyError('Installed source is writable by others')
        if candidate not in (path, resolved) and not (stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)):
            raise VerifyError('Invalid installed source ancestry')
        if candidate == resolved and not stat.S_ISREG(info.st_mode):
            raise VerifyError('Invalid installed source type or size')
    fd = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= limit:
            raise VerifyError('Invalid installed source type or size')
        # Match the checked inode, including its owner and permissions, before reading.
        if identity(before) != identity(target):
            raise VerifyError('Installed source changed before reading')
        data = stream.read(limit + 1)
        if len(data) > limit or identity(before) != identity(os.fstat(stream.fileno())):
            raise VerifyError('Installed source changed while reading')
    if identity(before) != identity(resolved.stat()) or path.resolve(strict=True) != resolved:
        raise VerifyError('Installed source was replaced while reading')
    return data


def mount_at(path, mountinfo):
    found = None
    seen = set()
    for line in mountinfo.splitlines():
        left, right = line.split(' - ', 1)
        left, right = left.split(), right.split()
        point = Path(re.sub(r'\\([0-7]{3})', lambda m: chr(int(m[1], 8)), left[4]))
        if point == path or point in path.parents:
            if point in seen:
                raise VerifyError('Stacked mounts on candidate path ancestry')
            seen.add(point)
            if found is None or len(str(point)) > len(str(found[0])):
                found = point, right[0], set(left[5].split(',')), set(right[2].split(','))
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
        if (not mount or mount[0] != RAM or mount[1] != 'tmpfs' or 'rw' not in mount[2]
                or not {'rw', 'noswap'} <= mount[3]):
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
    """Queue handled signals until an explicit dispatch or completed cleanup.

    These CLI programs spawn on the main thread. Temporary Python handlers do
    not block signals in the child: exec resets caught handlers to defaults.
    Ignored/default dispositions are left unchanged, and no preexec_fn is used.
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
        # Child acquisition or cleanup has finished. Block while restoring all
        # handlers so an arriving signal cannot interrupt restoration. This
        # mask is never active during Popen and is not inherited by its child.
        previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, saved)
        try:
            for signum, handler in saved.items():
                signal.signal(signum, handler)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)
        for signum, frame in pending:
            saved[signum](signum, frame)


def bounded_command(argv, limit, *, pass_fds=(), timeout=180, supervised=False, raw_crc=False):
    """Bound stdout while reading; do not capture or expose command stderr."""
    env = {'PATH': '/usr/sbin:/usr/bin:/sbin:/bin', 'LC_ALL': 'C',
           'LANG': 'C', 'HOME': '/', 'TMPDIR': str(RAM / 'tmp')}
    if raw_crc:
        # dracut 103 dispatches raw 070702 to xzcat. The caller has already
        # validated the archive; xzcat can pass its uncompressed bytes to cpio.
        env['XZ_DEFAULTS'] = '--force'
    process, selector = None, None
    try:
        # Keep one deferral scope from before spawn through the final reap.
        # Repeated handled signals cannot interrupt cleanup or release the PID
        # before the group's last signal, even at the spawn handoff.
        with deferred_spawn_signals() as check_signals:
            try:
                process = subprocess.Popen(argv, cwd='/', env=env, stdin=subprocess.DEVNULL,
                                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                           pass_fds=pass_fds, start_new_session=not supervised)
                # Setup failures must also terminate and reap the child.
                selector = selectors.DefaultSelector()
                selector.register(process.stdout, selectors.EVENT_READ)
                output = bytearray()
                deadline = time.monotonic() + timeout
                while True:
                    check_signals()
                    if not selector.get_map():
                        exited = os.waitid(os.P_PID, process.pid,
                                           os.WEXITED | os.WNOWAIT | os.WNOHANG)
                        if exited is not None:
                            if exited.si_code != os.CLD_EXITED or exited.si_status != 0:
                                raise VerifyError('Selected member could not be read')
                            break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise VerifyError('Member read timed out')
                    interval = min(remaining, .05)
                    if not selector.get_map():
                        time.sleep(interval)
                        continue
                    for key, _ in selector.select(interval):
                        block = os.read(key.fd, min(65536, limit + 1 - len(output)))
                        if not block:
                            selector.unregister(key.fileobj)
                        else:
                            output.extend(block)
                            if len(output) > limit:
                                raise VerifyError('Selected member exceeds its size limit')
                # Establish completion while the leader PID is still retained;
                # cancellation queued by the last observation still cleans up.
                check_signals()
            except BaseException:
                if process is not None:
                    try:
                        if supervised:
                            # The controller owns the shared group and keeps
                            # its leader reserved until its final group signal.
                            os.kill(process.pid, signal.SIGKILL)
                        else:
                            os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    try:
                        process.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                raise
            # Success needs no group signal. Reap outside the cleanup handler
            # so no later exception can signal a released process-group number.
            process.wait(timeout=5)
            return bytes(output)
    finally:
        try:
            if selector is not None:
                selector.close()
        finally:
            if process is not None:
                process.stdout.close()


def extract_member(fd, name, *, supervised=False, maintenance_lock_fd=None, raw_crc=False):
    if name not in MEMBERS:
        raise VerifyError('Member is outside the public exitrd allowlist')
    # lsinitrd and the commands it execs may outlive their controller. Keep
    # the shared lock description alongside the read-only candidate descriptor.
    inherited = (fd,) if maintenance_lock_fd is None else (fd, maintenance_lock_fd)
    return bounded_command([str(LSINITRD), '-f', name, '/proc/self/fd/' + str(fd)],
                           MEMBERS[name], pass_fds=inherited, supervised=supervised, raw_crc=raw_crc)


def zstd_frame(source):
    """Decode precisely one frame and leave the source at the next boundary.

    Fedora's Python 3.13 lacks compression.zstd. Use libzstd's stable streaming
    interface; a CLI concatenating frames would hide their kernel boundaries.
    """
    class Buffer(ctypes.Structure):
        _fields_ = [('data', ctypes.c_void_p), ('size', ctypes.c_size_t), ('pos', ctypes.c_size_t)]
    lib = ctypes.CDLL('libzstd.so.1')
    ptr = ctypes.c_void_p
    size = ctypes.c_size_t
    for name, result, args in (
            ('ZSTD_createDCtx', ptr, []), ('ZSTD_freeDCtx', size, [ptr]),
            ('ZSTD_DCtx_setParameter', size, [ptr, ctypes.c_int, ctypes.c_int]),
            ('ZSTD_decompressStream', size, [ptr, ctypes.POINTER(Buffer), ctypes.POINTER(Buffer)]),
            ('ZSTD_isError', ctypes.c_uint, [size])):
        fn = getattr(lib, name)
        fn.restype, fn.argtypes = result, args
    ctx = lib.ZSTD_createDCtx()
    if not ctx:
        raise VerifyError('Cannot initialize outer archive decoder')
    try:
        # ZSTD_d_windowLogMax (public zstd.h enum): cap decoder RAM at 128 MiB.
        if lib.ZSTD_isError(lib.ZSTD_DCtx_setParameter(ctx, 100, 27)):
            raise VerifyError('Cannot limit outer archive decoder')
        output = ctypes.create_string_buffer(BLOCK)
        while chunk := compressed_input(source):
            incoming = Buffer(ctypes.cast(ctypes.c_char_p(chunk), ptr), len(chunk), 0)
            while True:
                outgoing = Buffer(ctypes.addressof(output), BLOCK, 0)
                result = lib.ZSTD_decompressStream(ctx, ctypes.byref(outgoing), ctypes.byref(incoming))
                if lib.ZSTD_isError(result):
                    raise VerifyError('Invalid compressed outer archive')
                if outgoing.pos:
                    yield output.raw[:outgoing.pos]
                if result == 0:
                    source.seek(incoming.pos - len(chunk), os.SEEK_CUR)
                    return
                if incoming.pos == incoming.size and outgoing.pos < BLOCK:
                    break
        raise VerifyError('Truncated compressed outer archive')
    finally:
        lib.ZSTD_freeDCtx(ctx)


LZ4_LEGACY_MAGIC = b'\x02\x21\x4c\x18'


def lz4_legacy_frame(source):
    """Decode dracut's lz4 -l stream using the kernel's 8 MiB block limit."""
    lib = ctypes.CDLL('liblz4.so.1')
    lib.LZ4_compressBound.argtypes = [ctypes.c_int]
    lib.LZ4_compressBound.restype = ctypes.c_int
    lib.LZ4_decompress_safe.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
    lib.LZ4_decompress_safe.restype = ctypes.c_int
    block_size = 8 * 1024**2
    max_input = lib.LZ4_compressBound(block_size)
    output = ctypes.create_string_buffer(block_size)
    compressed_input(source, 4)  # Magic already checked by the dispatcher.
    while True:
        word = compressed_input(source, 4)
        if not any(word):
            # At EOF Heads pads to a 512-byte boundary before appending newc.
            # unlz4 needs four zeros there to stop before the appended header.
            if len(word) < 4 and len(word) + (-source.tell() % 512) < 4:
                raise VerifyError('Insufficient LZ4 padding for the Heads overlay')
            # unlz4 leaves zero padding for the outer initramfs reader.
            source.seek(-len(word), os.SEEK_CUR)
            return
        if word == LZ4_LEGACY_MAGIC:
            continue  # The kernel also joins consecutive legacy streams.
        size = int.from_bytes(word, 'little')
        if len(word) != 4 or size > max_input:
            raise VerifyError('Invalid compressed outer archive')
        chunk = compressed_input(source, size)
        if len(chunk) != size:
            raise VerifyError('Truncated compressed outer archive')
        length = lib.LZ4_decompress_safe(chunk, output, size, block_size)
        if length <= 0:
            raise VerifyError('Invalid compressed outer archive')
        for offset in range(0, length, BLOCK):
            yield output[offset:min(offset + BLOCK, length)]


def compressed_input(source, size=BLOCK):
    chunk = source.read(size)
    if source.tell() > MAX_IMAGE:
        raise VerifyError('Candidate grew beyond its size limit')
    return chunk


def decompressed_frame(source, magic):
    """Bound each decode and preserve unconsumed input, even after a trailer."""
    if magic.startswith(b'\x28\xb5\x2f\xfd'):
        yield from zstd_frame(source)
        return
    if magic.startswith(LZ4_LEGACY_MAGIC):
        yield from lz4_legacy_frame(source)
        return
    gzip = magic.startswith(b'\x1f\x8b')
    if gzip:
        decoder = zlib.decompressobj(31)
    elif magic.startswith(b'BZh'):
        decoder = bz2.BZ2Decompressor()
    elif magic.startswith((b'\xfd7zXZ\x00', b'\x5d\x00')):
        decoder = lzma.LZMADecompressor(memlimit=128 * 1024**2)
    else:
        raise VerifyError('Unsupported outer archive compression')
    chunk = b''
    while not decoder.eof:
        if (gzip and not chunk) or (not gzip and decoder.needs_input):
            chunk = compressed_input(source)
            if not chunk:
                raise VerifyError('Truncated compressed outer archive')
        data = decoder.decompress(chunk, BLOCK)
        if data:
            yield data
        chunk = decoder.unconsumed_tail if gzip else b''
    source.seek(-len(decoder.unused_data), os.SEEK_CUR)


class FrameReader(io.RawIOBase):
    """Adapt bounded decompressor chunks to a buffered file, never caching a frame."""
    def __init__(self, chunks):
        self.chunks = chunks
        self.pending = b''

    def readable(self):
        return True

    def readinto(self, dest):
        if not self.pending:
            self.pending = next(self.chunks, b'')
        count = min(len(dest), len(self.pending))
        dest[:count] = self.pending[:count]
        self.pending = self.pending[count:]
        return count

    def close(self):
        self.chunks.close()
        super().close()


def scan_outer_inventory(fd, public_members=MEMBERS):
    """Hash selected public files at unique regular entries across all archives.

    Never unpack any file. Other bodies, including the detached header, are only
    advanced in bounded chunks. A symlink elsewhere in the image is ordinary;
    a member *under* such a path makes its effective destination ambiguous.
    """
    public = {os.fsencode(n): n for n in public_members}
    required = public.keys() | {b'etc/crypttab', b'luks/header.img'}
    digests = {}
    raw_crc = False
    seen = set()
    directories = {b''}
    names, nondirs = set(), set()
    total = entries = name_bytes = 0
    image_size = os.fstat(fd).st_size
    if not 0 < image_size <= MAX_IMAGE:
        raise VerifyError('Invalid outer archive size')

    def account(count):
        nonlocal total
        total += count
        if total > MAX_OUTER_BYTES:
            raise VerifyError('Expanded outer archive exceeds its size limit')

    def read(stream, n):
        account(n)
        data = stream.read(n)
        if len(data) != n:
            raise VerifyError('Truncated outer archive')
        return data

    def skip_padding(stream):
        skipped = 0
        while data := stream.peek(1):
            padding = len(data) - len(data.lstrip(b'\0'))
            if padding:
                read(stream, padding)
                skipped += padding
            if padding < len(data):
                return True, skipped
        return False, skipped

    def archive(stream):
        nonlocal entries, name_bytes
        while True:
            header = read(stream, 110)
            if header[:6] not in (b'070701', b'070702') or not re.fullmatch(b'[0-9a-fA-F]{104}', header[6:]):
                raise VerifyError('Malformed outer newc header')
            fields = [int(header[i:i+8], 16) for i in range(6, 110, 8)]
            mode, links, length, namesize, crc = fields[1], fields[4], fields[6], fields[11], fields[12]
            entries += 1
            name_bytes += namesize
            if not 1 <= namesize <= 4096 or entries > 200000 or name_bytes > 32 * 1024**2:
                raise VerifyError('Outer archive inventory exceeds its limits')
            raw = read(stream, namesize)
            read(stream, -(110 + namesize) % 4)
            name = raw.rstrip(b'\0')
            if raw == name or not name or b'\0' in name or name.startswith(b'/') or b'..' in name.split(b'/'):
                raise VerifyError('Unsupported outer archive pathname')
            if name == b'TRAILER!!!':
                if length:
                    raise VerifyError('Invalid outer archive trailer')
                return
            kind = stat.S_IFMT(mode)
            if kind != stat.S_IFDIR and name.split(b'/')[-1] in (b'', b'.'):
                raise VerifyError('Malformed outer archive pathname')
            # mkdir("parent/.") cannot create a missing parent. A trailing
            # slash on its own is valid for a directory, including "./".
            ends_in_dot = name.rstrip(b'/').rsplit(b'/', 1)[-1] == b'.'
            name = os.path.normpath(name)
            names.add(name)
            if kind == stat.S_IFDIR:
                if not ends_in_dot and os.path.dirname(name) in directories and not length:
                    directories.add(name)
            else:
                nondirs.add(name)
            if name in required:
                if name in seen or kind != stat.S_IFREG or links != 1:
                    raise VerifyError('Duplicate or nonregular protected outer member')
                # The kernel creates entries in order; an explicitly named
                # file can be present in cpio's listing before its directory.
                if os.path.dirname(name) not in directories:
                    raise VerifyError('Missing or non-directory protected outer parent')
                seen.add(name)
            member = public.get(name)
            if member is not None and length > MEMBERS[member]:
                raise VerifyError('Selected member exceeds its size limit')
            digest = hashlib.sha256() if member is not None else None
            remaining = length
            checksum = 0
            if stream is source and digest is None and header[:6] == b'070701':
                # The ordinary raw detached header can be skipped entirely.
                # A compressed member still needs to pass through the decoder.
                account(remaining)
                if stream.seek(remaining, os.SEEK_CUR) > image_size:
                    raise VerifyError('Truncated outer archive')
                remaining = 0
            while remaining:
                block = read(stream, min(remaining, BLOCK))
                if digest is not None:
                    digest.update(block)
                if header[:6] == b'070702':
                    checksum += sum(block)
                remaining -= len(block)
            # GNU cpio stores zero on symlinks even when the target is nonempty.
            if checksum % (1 << 32) != crc and not (kind == stat.S_IFLNK and crc == 0):
                raise VerifyError('Invalid outer archive checksum or selected bytes')
            if digest is not None:
                digests[member] = digest.digest()
            read(stream, -length % 4)

    with os.fdopen(os.dup(fd), 'rb', buffering=BLOCK) as source:
        source.seek(0)
        while skip_padding(source)[0]:
            # peek(n) may return fewer than n bytes at a buffer boundary.
            offset = source.tell()
            magic = source.read(6)
            source.seek(offset)
            if magic in (b'070701', b'070702'):
                if offset % 4:
                    raise VerifyError('Misaligned outer newc archive')
                if magic == b'070702':
                    raw_crc = True
                archive(source)
            else:
                with io.BufferedReader(FrameReader(decompressed_frame(source, magic)), BLOCK) as frame:
                    present, skipped = skip_padding(frame)
                    if not present:
                        raise VerifyError('Empty compressed outer archive')
                    while present:
                        if skipped % 4:
                            raise VerifyError('Misaligned compressed outer newc archive')
                        archive(frame)
                        present, skipped = skip_padding(frame)
    if seen != required:
        raise VerifyError('Missing protected outer archive member')
    ordered = sorted(names)
    for name in nondirs:
        child = bisect_left(ordered, name + b'/')
        if child < len(ordered) and ordered[child].startswith(name + b'/'):
            raise VerifyError('Non-directory ancestor in outer archive')
    return digests, raw_crc


def check_public_bytes(digests, public):
    if digests != {n: hashlib.sha256(data).digest() for n, data in public.items()}:
        raise VerifyError('Invalid outer archive checksum or selected bytes')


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
    expected_inner = {key: metadata[key] for key in INTERNAL_FIELDS}
    # Python container equality conflates JSON true, 1 and 1.0.
    if json.dumps(inner, sort_keys=True) != json.dumps(expected_inner, sort_keys=True):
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
    provider_paths = builder.openssl_provider_paths()
    provider_sources = sorted(set(provider_paths.values()))
    if metadata['providers'] != provider_sources or not any(Path(p).name == 'legacy.so' for p in provider_paths):
        raise VerifyError('Installed OpenSSL providers differ from the build')
    expected_sources = set(builder.SOURCE_FILES) | set(provider_sources)
    hashes = metadata['source_sha256']
    if not isinstance(hashes, dict) or set(hashes) != expected_sources:
        raise VerifyError('Installed source inventory differs from the build')
    for source, expected in hashes.items():
        if not isinstance(expected, str) or not HEX.fullmatch(expected) or sha256(source_reader(source)) != expected:
            raise VerifyError('Installed source checksum differs from the build')
    for lookup, source in provider_paths.items():
        if lookup != source and sha256(source_reader(lookup)) != hashes[source]:
            raise VerifyError('OpenSSL provider lookup differs from its verified source')
    # Match the stock scripts, every copied ELF, their interpreters and all
    # selected providers using the same checks as the builder.
    copied = builder.verify_installed_bytes(entries, hashes, provider_paths.items())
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


def check_swap():
    """lsinitrd and the verifier also hold candidate bytes in process memory."""
    try:
        rows = Path('/proc/swaps').read_bytes().splitlines()
        if not rows or rows[0].split() != [b'Filename', b'Type', b'Size', b'Used', b'Priority']:
            raise VerifyError('Cannot identify active swap')
        for row in rows[1:]:
            fields = row.split()
            if len(fields) != 5 or fields[1] != b'partition':
                raise VerifyError('Verification requires disabled swap or memory-only zram')
            info = Path(os.fsdecode(fields[0])).stat()
            if not stat.S_ISBLK(info.st_mode):
                raise VerifyError('Cannot identify active swap device')
            dev = info.st_rdev
            sysdev = Path(f'/sys/dev/block/{os.major(dev)}:{os.minor(dev)}').resolve(strict=True)
            if sysdev.parent != Path('/sys/devices/virtual/block') or not re.fullmatch(r'zram[0-9]+', sysdev.name):
                raise VerifyError('Disk-backed swap is active')
            try:
                backing = (sysdev / 'backing_dev').read_bytes().strip()
            except FileNotFoundError:
                continue  # The zram driver was built without writeback support.
            if backing != b'none':
                raise VerifyError('Active zram swap has a writeback device')
    except OSError as exc:
        raise VerifyError('Cannot verify active swap configuration') from exc


@contextmanager
def checked_image(image, kernel):
    check_swap()
    initial = guard_candidate(image, kernel)
    fd = os.open(image, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    try:
        if identity(initial) != identity(os.fstat(fd)):
            raise VerifyError('Candidate was replaced before reading')
        if os.pread(fd, 2, 0) == b'MZ':
            raise VerifyError('UEFI containers are not supported')
        before = hash_fd(fd)
        yield fd, before
        after = hash_fd(fd)
        final = guard_candidate(image, kernel)
        if before != after or identity(initial) != identity(final) or identity(initial) != identity(os.fstat(fd)):
            raise VerifyError('Candidate changed during verification')
    finally:
        os.close(fd)


def verify_candidate(image, kernel, *, supervised=False, maintenance_lock_fd=None, header_inventory=False):
    with checked_image(image, kernel) as (fd, before):
        if header_inventory:
            # The maintenance CLI already holds its lock and separately checks
            # header/crypttab contents and the module list with lsinitrd.
            scan_outer_inventory(fd, (MODULE_LIST,))
            return {'status': 'header-inventory-checked', 'kernel': kernel}
        trusted = {path: trusted_file(path, no_symlink=True) for path in
                   (BUILDER, MODULE / 'module-setup.sh', MODULE / 'stage-exitrd.sh', LSINITRD)}
        builder = load_builder(trusted[BUILDER])
        digests, raw_crc = scan_outer_inventory(fd)
        public = {name: extract_member(fd, name, supervised=supervised,
                                      maintenance_lock_fd=maintenance_lock_fd, raw_crc=raw_crc)
                  for name in MEMBERS}
        if public[HOOK] != trusted[MODULE / 'stage-exitrd.sh']:
            raise VerifyError('Embedded boot hook differs from the installed hook')
        modules = public[MODULE_LIST].decode('ascii').splitlines()
        if (not modules or len(modules) != len(set(modules))
                or any(not re.fullmatch(r'[A-Za-z0-9_.+-]+', name) for name in modules)
                or not {'v56-exitrd', 'datashur-maint'} <= set(modules)):
            raise VerifyError('Required outer dracut modules are absent or malformed')
        check_public_bytes(digests, public)
        payload_hash, count = verify_payload(builder, public[PAYLOAD], public[MANIFEST], public[PAYLOAD_SUM], kernel)
    for path, content in trusted.items():
        if trusted_file(path, no_symlink=True) != content:
            raise VerifyError('Verifier installation changed during verification')
    return {'schema': 1, 'status': 'verified', 'kernel': kernel,
            'image_sha256': before, 'payload_sha256': payload_hash,
            'payload_entries': count, 'verification': 'static-only'}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--image', required=True)
    parser.add_argument('--kernel', required=True)
    parser.add_argument('--header-inventory', action='store_true',
                        help='check the outer inventory required by header-only maintenance')
    parser.add_argument('--supervised', action='store_true',
                        help='controller owns this exclusive process group and its final cleanup')
    parser.add_argument('--maintenance-lock-fd', type=int, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.supervised and (os.getpgrp() != os.getpid() or os.getsid(0) != os.getpid()):
        parser.error('supervised verification requires its own session/process-group leader')
    verification = {'supervised': True} if args.supervised else {}
    if args.header_inventory:
        verification['header_inventory'] = True
    if args.maintenance_lock_fd is not None:
        fd = args.maintenance_lock_fd
        if not args.supervised or fd < 3:
            parser.error('maintenance lock descriptor requires a supervised verifier and a non-stdio descriptor')
        try:
            if not os.path.samestat(os.fstat(fd), MAINTENANCE_LOCK.lstat()):
                parser.error('unexpected maintenance lock descriptor')
            # Inherit it only at the explicit member-reader launch below.
            os.set_inheritable(fd, False)
        except OSError:
            parser.error('cannot identify inherited maintenance lock')
        verification['maintenance_lock_fd'] = fd
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.umask(0o077)
    sys.dont_write_bytecode = True
    # WNOWAIT requires waitable children; an inherited SIG_IGN auto-reaps them.
    # Set this only at CLI startup, never when importing the verifier.
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    def interrupted(signum, frame):
        raise VerifyError('Candidate verification interrupted')
    old_handlers = {sig: signal.signal(sig, interrupted)
                    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    try:
        result = verify_candidate(Path(args.image), args.kernel, **verification)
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
