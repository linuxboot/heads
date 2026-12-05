#!/usr/bin/python3
"""Build a clean, uncompressed dracut-103 shutdown payload in noswap tmpfs.

This builds tools only. It never activates an image, runs shutdown, or opens a
volume. The archive verifier is pure Python and never extracts its input.
Reviewed upstream: dracut-ng tag 103 dracut.sh, dracut-init.sh and modules
99base, 99shutdown, 90dm, 95udev-rules, 90crypt (provider selection only).
"""

import argparse
import hashlib
import json
import os
import posixpath
from pathlib import Path, PurePosixPath
import re
import resource
import stat
import struct
import subprocess
import sys
from dataclasses import dataclass, replace


class BuildError(Exception):
    pass


MODULES = {"base", "shutdown", "dm", "udev-rules"}
REQUIRED = ("bin/sh", "shutdown", "usr/sbin/cryptsetup", "usr/sbin/dmsetup",
            "usr/bin/mount", "usr/bin/umount", "usr/bin/mountpoint",
            "usr/bin/findmnt", "usr/bin/grep", "usr/bin/mkdir", "usr/bin/rmdir",
            "usr/bin/mktemp", "usr/bin/readlink", "usr/bin/cpio",
            "usr/bin/sha256sum", "usr/bin/cat", "usr/bin/stat", "usr/bin/sleep",
            "usr/bin/timeout", "usr/sbin/losetup", "usr/sbin/poweroff",
            "usr/sbin/reboot", "usr/sbin/halt")
EXTRA_TOOLS = "cryptsetup cpio sha256sum mountpoint findmnt grep rmdir mktemp"
CHECKSUMS = "etc/v56-exitrd/SHA256SUMS"
METADATA = "etc/v56-exitrd/metadata.json"
EMERGENCY_POLICY = "etc/cmdline.d/00-v56-exitrd.conf"
EMERGENCY_CONTENT = b"rd.shell=0 rd.emergency=poweroff\n"
SYSTEMD_CONFIG = "etc/conf.d/systemd.conf"
# dracut 103 generates these four literal assignments even when only
# udev-rules is included. Check the bytes; never source this configuration.
SYSTEMD_CONFIGURATIONS = {
    (f'systemdutildir="{util_dir}"\n'
     f'systemdsystemunitdir="{unit_dir}"\n'
     'systemdsystemconfdir="/etc/systemd/system"\n'
     'systemdnetworkconfdir="/etc/systemd/network"\n').encode("ascii"): util_dir
    for util_dir in ("/lib/systemd", "/usr/lib/systemd")
    for unit_dir in ("/lib/systemd/system", "/usr/lib/systemd/system")
}
CHAR_DEVICES = {"dev/null": (1, 3), "dev/kmsg": (1, 11),
                "dev/console": (5, 1), "dev/random": (1, 8), "dev/urandom": (1, 9)}
MAX_BYTES = 128 * 1024 * 1024
MAX_ENTRIES = 12000
ALLOWED_RAM_ROOTS = (Path("/run/v56-exitrd-build-r3"), Path("/run/datashur-maint/tmp"))
GENERATED_SETUID_MOUNTS = frozenset({"usr/bin/mount", "usr/bin/umount"})
SAFE_NAME = re.compile(r"[A-Za-z0-9_+.,:@=-]+\Z")
SOURCE_FILES = (
    "/usr/bin/dracut", "/usr/lib/dracut/dracut-init.sh",
    "/usr/lib/dracut/dracut-functions.sh",
    "/usr/lib/dracut/modules.d/99base/module-setup.sh",
    "/usr/lib/dracut/modules.d/99base/dracut-lib.sh",
    "/usr/lib/dracut/modules.d/99base/dracut-dev-lib.sh",
    "/usr/lib/dracut/modules.d/99shutdown/module-setup.sh",
    "/usr/lib/dracut/modules.d/99shutdown/shutdown.sh",
    "/usr/lib/dracut/modules.d/90dm/module-setup.sh",
    "/usr/lib/dracut/modules.d/90dm/dm-shutdown.sh",
    "/usr/lib/dracut/modules.d/95udev-rules/module-setup.sh",
)


@dataclass(frozen=True)
class Entry:
    name: str
    mode: int
    data: bytes = b""
    rdevmajor: int = 0
    rdevminor: int = 0


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canonical_name(name):
    if name in (".", "./"):
        return "."
    if name.startswith("./"):
        name = name[2:]
    parts = name.split("/")
    if not name or name.startswith("/") or any(p in ("", ".", "..") or not SAFE_NAME.fullmatch(p) for p in parts):
        raise BuildError("Unsafe or unsupported archive pathname")
    return name


def reviewed_generated_setuid_mount(name, mode, content):
    # Fedora's installed utilities can be setuid. The root-only shutdown
    # environment needs their executable bytes, not setuid privileges.
    return (name in GENERATED_SETUID_MOUNTS
            and mode == stat.S_IFREG | 0o4755
            and content.startswith(b"\x7fELF"))


def parse_newc(data, *, allow_generated_setuid=False):
    """Strict one-archive newc parser; no filesystem access or extraction."""
    if len(data) > MAX_BYTES:
        raise BuildError("Payload exceeds size limit")
    entries, pos = {}, 0
    while True:
        if pos + 110 > len(data) or data[pos:pos + 6] != b"070701":
            raise BuildError("Expected a single uncompressed newc archive")
        try:
            values = [int(data[pos + 6 + i * 8:pos + 14 + i * 8], 16) for i in range(13)]
        except ValueError as exc:
            raise BuildError("Invalid newc header") from exc
        _, mode, uid, gid, nlink, _, size, _, _, rmaj, rmin, namesize, check = values
        if not 1 <= namesize <= 4096 or check or uid or gid:
            raise BuildError("Unexpected newc ownership, name length or checksum")
        pos += 110
        rawname = data[pos:pos + namesize]
        if len(rawname) != namesize or not rawname.endswith(b"\0") or b"\0" in rawname[:-1]:
            raise BuildError("Malformed newc pathname")
        try:
            name = rawname[:-1].decode("ascii")
        except UnicodeDecodeError as exc:
            raise BuildError("Non-ASCII archive pathname") from exc
        pos = (pos + namesize + 3) & ~3
        if pos + size > len(data):
            raise BuildError("Truncated newc member")
        content = data[pos:pos + size]
        pos = (pos + size + 3) & ~3
        if name == "TRAILER!!!":
            if size or any(data[pos:]):
                raise BuildError("Unexpected data after newc trailer")
            return entries
        name = canonical_name(name)
        if name in entries or len(entries) >= MAX_ENTRIES:
            raise BuildError("Duplicate pathname or excessive archive members")
        kind = stat.S_IFMT(mode)
        if kind not in (stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK, stat.S_IFCHR):
            raise BuildError("Unsupported archive object")
        if kind != stat.S_IFDIR and nlink != 1:
            raise BuildError("Hard-linked archive members are not supported")
        if kind in (stat.S_IFDIR, stat.S_IFCHR) and content:
            raise BuildError("Unexpected object content")
        if mode & (stat.S_ISUID | stat.S_ISGID):
            if not (allow_generated_setuid
                    and reviewed_generated_setuid_mount(name, mode, content)):
                raise BuildError(f"Privileged mode bits in payload: {name} "
                                 f"(mode {stat.S_IMODE(mode):04o})")
        entries[name] = Entry(name, mode, content, rmaj, rmin)


def pack_newc(entries):
    output = bytearray()
    for ino, entry in enumerate(list(sorted(entries.values(), key=lambda e: e.name)) + [Entry("TRAILER!!!", 0)], 1):
        name = entry.name.encode("ascii") + b"\0"
        nlink = 2 if stat.S_ISDIR(entry.mode) else 1
        fields = (ino, entry.mode, 0, 0, nlink, 0, len(entry.data), 0, 0,
                  entry.rdevmajor, entry.rdevminor, len(name), 0)
        output.extend(b"070701" + b"".join(f"{v:08x}".encode() for v in fields))
        output.extend(name)
        output.extend(b"\0" * (-len(output) % 4))
        output.extend(entry.data)
        output.extend(b"\0" * (-len(output) % 4))
    output.extend(b"\0" * (-len(output) % 512))
    if len(output) > MAX_BYTES:
        raise BuildError("Payload exceeds size limit")
    return bytes(output)


def resolve_entry(entries, name, allow_missing=False):
    """Resolve links inside the archive, with no host-filesystem resolution."""
    pending, resolved, visits = name.lstrip("/").split("/"), [], 0
    while pending:
        component = pending.pop(0)
        if component in ("", "."):
            continue
        if component == "..":
            if not resolved:
                raise BuildError("Archive symlink escapes its root")
            resolved.pop()
            continue
        candidate = "/".join(resolved + [component])
        entry = entries.get(candidate)
        if entry and stat.S_ISLNK(entry.mode):
            visits += 1
            if visits > 40:
                raise BuildError("Archive symlink cycle")
            try:
                target = entry.data.decode("ascii")
            except UnicodeDecodeError as exc:
                raise BuildError("Non-ASCII link target") from exc
            if not target or "\0" in target or "\n" in target or "\\" in target:
                raise BuildError("Invalid link target")
            if target.startswith("/"):
                resolved = []
            pending = target.split("/") + pending
        else:
            if entry and pending and not stat.S_ISDIR(entry.mode):
                raise BuildError("Archive path traverses a non-directory")
            resolved.append(component)
    result = "/".join(resolved)
    if result not in entries and not allow_missing:
        raise BuildError("Missing link target or dependency: " + name)
    return result


def normalize_generated(entries):
    """Remove unnecessary host loader input, normalize account metadata."""
    result = dict(entries)
    for name in list(result):
        entry = result[name]
        if entry.mode & (stat.S_ISUID | stat.S_ISGID):
            if not reviewed_generated_setuid_mount(name, entry.mode, entry.data):
                raise BuildError("Unexpected privileged generated member: " + name)
            result[name] = replace(entry, mode=entry.mode & ~stat.S_ISUID)
        if name == "etc/ld.so.conf" or name.startswith("etc/ld.so.conf.d/"):
            del result[name]
    if "etc/passwd" in result:
        result["etc/passwd"] = replace(result["etc/passwd"], data=b"root:*:0:0::/root:/bin/sh\nnobody:*:65534:65534::/:/sbin/nologin\n")
    if "etc/group" in result:
        clean = []
        for line in result["etc/group"].data.decode("ascii").splitlines():
            fields = line.split(":")
            if len(fields) != 4 or not re.fullmatch(r"[a-z_][a-z0-9_-]*", fields[0]) or not fields[2].isdigit():
                raise BuildError("Unexpected generated group record")
            clean.append(f"{fields[0]}:*:{fields[2]}:")
        result["etc/group"] = replace(result["etc/group"], data=("\n".join(clean) + "\n").encode())
    if EMERGENCY_POLICY in result:
        raise BuildError("Unexpected pre-existing shutdown policy")
    result[EMERGENCY_POLICY] = Entry(EMERGENCY_POLICY, stat.S_IFREG | 0o600, EMERGENCY_CONTENT)
    if "log" in result and (not stat.S_ISDIR(result["log"].mode) or result["log"].data):
        raise BuildError("Unexpected existing log entry")
    result["log"] = Entry("log", stat.S_IFDIR | 0o700)
    # Absolute links would escape the staging directory before chroot. Resolve
    # them in the archive's namespace, then retain only relative links.
    for name, entry in list(result.items()):
        if stat.S_ISLNK(entry.mode):
            target = resolve_entry(result, name, allow_missing=True)
            relative = posixpath.relpath(target, posixpath.dirname(name) or ".")
            result[name] = replace(entry, data=relative.encode("ascii"))
    return result


def validate_standard_systemd_config(entries):
    entry = entries.get(SYSTEMD_CONFIG)
    if entry is None:
        return
    if not stat.S_ISREG(entry.mode):
        raise BuildError("Generated systemd.conf must be a regular file")
    util_dir = SYSTEMD_CONFIGURATIONS.get(entry.data)
    if util_dir is None:
        raise BuildError("Generated systemd.conf differs from the four reviewed directory assignments")
    daemon = entries[resolve_entry(entries, util_dir + "/systemd-udevd")]
    if (not stat.S_ISREG(daemon.mode) or not daemon.mode & 0o111
            or not daemon.data.startswith(b"\x7fELF")):
        raise BuildError("Generated systemd.conf does not point to the included systemd-udevd ELF")


def validate_paths(entries):
    validate_standard_systemd_config(entries)
    allowed_roots = {"bin", "sbin", "lib", "lib64", "usr", "etc", "var", "run", "dev", "proc", "sys", "sysroot", "root", "tmp", "oldroot", "oldsys", "log"}
    etc_files = {"etc/passwd", "etc/group", "etc/mtab", "etc/os-release", "etc/initrd-release", "etc/ld.so.cache", "etc/fstab", METADATA, CHECKSUMS, EMERGENCY_POLICY, SYSTEMD_CONFIG}
    forbidden_parts = {"luks", "secret.key", "header.img", "crypttab", "shadow", "gshadow", "machine-id", "ssh", "gnupg", ".ssh", ".gnupg"}
    for name, entry in entries.items():
        kind = stat.S_IFMT(entry.mode)
        if entry.mode & (stat.S_ISUID | stat.S_ISGID):
            raise BuildError("Privileged mode bits in final payload: " + name)
        if name == ".":
            if kind != stat.S_IFDIR:
                raise BuildError("Archive root is not a directory")
            continue
        parts = name.split("/")
        if set(parts) & forbidden_parts or parts[0] == "home" or (parts[0] == "root" and len(parts) > 1):
            raise BuildError("Forbidden sensitive pathname: " + name)
        if parts[0] not in allowed_roots and name not in ("init", "shutdown"):
            raise BuildError("Unexpected top-level archive member: " + name)
        if kind == stat.S_IFCHR:
            if CHAR_DEVICES.get(name) != (entry.rdevmajor, entry.rdevminor):
                raise BuildError("Unexpected device node")
        elif entry.rdevmajor or entry.rdevminor:
            raise BuildError("Unexpected device numbers")
        if kind in (stat.S_IFREG, stat.S_IFLNK):
            if parts[0] in {"dev", "run", "proc", "sys", "sysroot", "oldroot", "oldsys", "tmp", "root", "log"}:
                raise BuildError("Runtime or user data in payload: " + name)
            if parts[0] == "etc" and name not in etc_files and not name.startswith("etc/udev/rules.d/"):
                raise BuildError("Unexpected host configuration: " + name)
            if parts[0] == "var" and not (name.startswith("var/lib/dracut/") or name in ("var/run", "var/lock", "var/log")):
                raise BuildError("Unexpected state in payload: " + name)
        if kind == stat.S_IFREG:
            if entry.data.startswith((b"LUKS\xba\xbe", b"SKUL\xba\xbe")):
                raise BuildError("LUKS header material in payload")
            if name == "etc/fstab" and entry.data.strip():
                raise BuildError("Nonempty fstab in clean payload")
            if name == EMERGENCY_POLICY and entry.data != EMERGENCY_CONTENT:
                raise BuildError("Shutdown emergency policy differs from reviewed content")
            if entry.mode & 0o022:
                raise BuildError("Writable-by-others payload file")
        if kind == stat.S_IFLNK:
            if entry.data.startswith(b"/"):
                raise BuildError("Absolute link remains in payload")
            target = resolve_entry(entries, name, allow_missing=True)
            if name == "etc/mtab" and target == "proc/self/mounts":
                continue
            if name in ("var/run", "var/lock") and target in ("run", "run/lock"):
                continue
            if name == "var/log" and target == "run/log":
                continue
            if target not in entries:
                raise BuildError("Dangling archive symlink: " + name)
        # A member beneath an archive symlink can overwrite a different member
        # during extraction; dracut's find output must already be canonical.
        parent = str(PurePosixPath(name).parent)
        if parent != "." and resolve_entry(entries, parent, allow_missing=True) != parent:
            raise BuildError("Archive member is stored below a symlink: " + name)


def elf_dependencies(data, *, shared_object=False):
    """Read x86_64 ELF interpreter/DT_NEEDED; never execute a copied binary."""
    if not data.startswith(b"\x7fELF"):
        if shared_object:
            raise BuildError("ELF dependency is not an ELF shared object")
        return None, [], []
    if len(data) < 64 or data[4:6] != b"\x02\x01" or struct.unpack_from("<H", data, 18)[0] != 62:
        raise BuildError("Unsupported or malformed ELF in payload")
    if shared_object and struct.unpack_from("<H", data, 16)[0] != 3:  # ET_DYN
        raise BuildError("ELF dependency is not a shared object")
    phoff = struct.unpack_from("<Q", data, 32)[0]
    phentsize, phnum = struct.unpack_from("<HH", data, 54)
    if phentsize != 56 or phnum > 128 or phoff + phnum * phentsize > len(data):
        raise BuildError("Invalid ELF program headers")
    loads, dynamic, dynamic_mapping, interp = [], None, None, None
    for i in range(phnum):
        kind, _, offset, vaddr, _, size, memsize, _ = struct.unpack_from("<IIQQQQQQ", data, phoff + i * 56)
        if offset + size > len(data):
            raise BuildError("Truncated ELF segment")
        if kind == 1:
            if shared_object and size > memsize:
                raise BuildError("ELF shared object has an invalid loadable segment")
            loads.append((vaddr, size, offset))
        elif kind == 2:
            if shared_object and dynamic is not None:
                raise BuildError("ELF shared object has multiple dynamic segments")
            dynamic = data[offset:offset + size]
            dynamic_mapping = vaddr, size, offset
        elif kind == 3:
            interp = data[offset:offset + size].rstrip(b"\0").decode("ascii")
    if shared_object:
        if not any(size for _, size, _ in loads) or not dynamic:
            raise BuildError("ELF shared object lacks loadable or dynamic metadata")
        dynaddr, dynsize, dynoffset = dynamic_mapping
        if not any(vaddr <= dynaddr and dynaddr + dynsize <= vaddr + size
                   and dynoffset == offset + dynaddr - vaddr
                   for vaddr, size, offset in loads):
            raise BuildError("ELF shared object's dynamic metadata is not loadable")
    needed, search_offsets, straddr, strsize = [], [], None, None
    terminated = False
    if dynamic:
        if len(dynamic) % 16:
            raise BuildError("Invalid ELF dynamic section")
        for offset in range(0, len(dynamic), 16):
            tag, value = struct.unpack_from("<qQ", dynamic, offset)
            if tag == 0:
                terminated = True
                break
            if shared_object and tag == 0x6FFFFFFB and value & 0x08000000:  # DT_FLAGS_1 / DF_1_PIE
                raise BuildError("ELF dependency is a PIE executable")
            if tag == 1:
                needed.append(value)
            elif tag == 5:
                straddr = value
            elif tag == 10:
                strsize = value
            elif tag in (15, 29):
                search_offsets.append(value)
    if shared_object and not terminated:
        raise BuildError("ELF shared object's dynamic metadata lacks DT_NULL")
    if not needed and not search_offsets:
        return interp, [], []
    strings = None
    if straddr is not None and strsize is not None:
        for vaddr, size, offset in loads:
            if vaddr <= straddr and straddr + strsize <= vaddr + size:
                strings = data[offset + straddr - vaddr:offset + straddr - vaddr + strsize]
                break
    if strings is None:
        raise BuildError("ELF dependency string table is absent")
    def string_at(offset):
        end = strings.find(b"\0", offset)
        if end < 0:
            raise BuildError("Unterminated ELF dependency")
        return strings[offset:end].decode("ascii")
    names = []
    for offset in needed:
        name = string_at(offset)
        if not SAFE_NAME.fullmatch(name):
            raise BuildError("Unsupported ELF dependency path")
        names.append(name)
    search_paths = [part for offset in search_offsets for part in string_at(offset).split(":")]
    return interp, names, search_paths


def validate_payload(entries):
    validate_paths(entries)
    policy = entries.get(EMERGENCY_POLICY)
    if policy is None:
        raise BuildError("Shutdown emergency policy absent")
    if not stat.S_ISREG(policy.mode) or policy.data != EMERGENCY_CONTENT:
        raise BuildError("Shutdown emergency policy must be a regular file with reviewed content")
    for name in REQUIRED:
        target = entries[resolve_entry(entries, name)]
        if not stat.S_ISREG(target.mode) or not target.mode & 0o111 or not target.data:
            raise BuildError("Required executable absent: " + name)
    for name in ("lib/dracut-lib.sh", "lib/dracut-dev-lib.sh", "lib/dracut/modules.txt", "var/lib/dracut/hooks/shutdown/25-dm-shutdown.sh"):
        target = entries[resolve_entry(entries, name)]
        if not stat.S_ISREG(target.mode) or not target.data:
            raise BuildError("Required dracut component absent: " + name)
    modentry = entries[resolve_entry(entries, "lib/dracut/modules.txt")]
    if set(modentry.data.decode("ascii").split()) != MODULES:
        raise BuildError("Unexpected dracut module set")
    for entry in entries.values():
        if not stat.S_ISREG(entry.mode):
            continue
        interp, needed, search_paths = elf_dependencies(entry.data)
        if interp:
            dependency = entries[resolve_entry(entries, interp)]
            if not stat.S_ISREG(dependency.mode):
                raise BuildError("ELF loader is not a regular file")
        for soname in needed:
            library_paths = []
            for path in search_paths:
                origin = "/" + str(PurePosixPath(entry.name).parent)
                expanded = path.replace("${ORIGIN}", origin).replace("$ORIGIN", origin)
                if not expanded.startswith("/") or "$" in expanded or not expanded:
                    raise BuildError("Unsupported dynamic-library search path")
                library_paths.append(expanded)
            library_paths.extend(("/usr/lib64", "/lib64", "/usr/lib", "/lib"))
            found = False
            for directory in library_paths:
                candidate = resolve_entry(entries, directory + "/" + soname, allow_missing=True)
                if candidate in entries and stat.S_ISREG(entries[candidate].mode):
                    library = entries[candidate]
                    # Reuse the same architecture/header checks even when the
                    # dependency precedes its own iteration through entries.
                    elf_dependencies(library.data, shared_object=True)
                    found = True
                    break
            if not found:
                raise BuildError("ELF dependency missing from standard paths: " + soname)


def verify_installed_bytes(entries, source_hashes):
    """Ensure standard shutdown scripts and copied ELF bytes were not patched."""
    scripts = {
        "shutdown": "/usr/lib/dracut/modules.d/99shutdown/shutdown.sh",
        "lib/dracut-lib.sh": "/usr/lib/dracut/modules.d/99base/dracut-lib.sh",
        "lib/dracut-dev-lib.sh": "/usr/lib/dracut/modules.d/99base/dracut-dev-lib.sh",
        "var/lib/dracut/hooks/shutdown/25-dm-shutdown.sh": "/usr/lib/dracut/modules.d/90dm/dm-shutdown.sh",
    }
    for destination, source in scripts.items():
        entry = entries[resolve_entry(entries, destination)]
        if digest(entry.data) != source_hashes[source]:
            raise BuildError("Standard shutdown component differs from installed source")
    copied = {}
    for entry in entries.values():
        if not stat.S_ISREG(entry.mode) or not entry.data.startswith(b"\x7fELF"):
            continue
        source = Path("/" + entry.name)
        if entry.name == "usr/bin/dracut-util":
            source = Path("/usr/lib/dracut/dracut-util")
        info = source.stat()
        if info.st_uid != 0 or info.st_mode & 0o022 or not stat.S_ISREG(info.st_mode):
            raise BuildError("Untrusted copied executable source")
        expected = digest(source.read_bytes())
        if digest(entry.data) != expected:
            raise BuildError("Copied executable differs from installed source: " + entry.name)
        copied[str(source)] = expected
    return copied


def clean_env(work):
    return {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C", "LANG": "C", "HOME": "/", "TMPDIR": str(work)}


def command(argv, env, timeout=30):
    result = subprocess.run(argv, env=env, cwd="/", stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False)
    if result.returncode:
        raise BuildError("Required command failed: " + argv[0])
    return result.stdout.decode("utf-8", errors="strict").strip()


def check_workdir(work, mountinfo=None):
    if not work.is_absolute() or work.resolve() != work or not any(work == root or root in work.parents for root in ALLOWED_RAM_ROOTS):
        raise BuildError("Work directory must be inside the designated /run RAM area")
    for parent in (work, *work.parents):
        info = parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise BuildError("Work directory ancestry must be root-owned and non-writable by others")
    rows = (Path("/proc/self/mountinfo").read_text() if mountinfo is None else mountinfo).splitlines()
    best = None
    for row in rows:
        before, after = row.split(" - ", 1)
        left, right = before.split(), after.split()
        point = Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), left[4]))
        if point == work or point in work.parents:
            if best is None or len(str(point)) > len(str(best[0])):
                best = point, right[0], set(left[5].split(",")) | set(right[2].split(","))
    if best is None or best[1] != "tmpfs" or "noswap" not in best[2] or "rw" not in best[2]:
        raise BuildError("Work directory is not on writable tmpfs with noswap")


def dracut_argv(work, raw, kernel, providers):
    return ["/usr/bin/dracut", "--conf", "/dev/null", "--confdir", str(work / "conf"),
            "--modules", "base shutdown dm", "--no-hostonly", "--no-hostonly-cmdline",
            "--no-hostonly-default-device", "--no-kernel", "--no-early-microcode",
            "--nomdadmconf", "--nolvmconf", "--nofscks", "--no-uefi", "--no-compress",
            "--nostrip", "--nohardlink", "--noprefix", "--tmpdir", str(work / "tmp"),
            "--logfile", str(work / "dracut.log"), "--install",
            EXTRA_TOOLS + " " + " ".join(providers), str(raw), kernel]


def build(args):
    if os.geteuid() != 0:
        raise BuildError("The real build requires root; importing and pure tests do not")
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.umask(0o077)
    work, output, manifest = map(Path, (args.work, args.output, args.manifest))
    check_workdir(work)
    if not re.fullmatch(r"[A-Za-z0-9_.+-]+", args.kernel):
        raise BuildError("Invalid kernel version")
    for destination in (output, manifest):
        if destination.parent != work or not SAFE_NAME.fullmatch(destination.name) or destination.exists() or destination.is_symlink():
            raise BuildError("Outputs must be new files directly inside the work directory")
    if output == manifest:
        raise BuildError("Archive and manifest must be separate")
    env = clean_env(work)
    version = command(["/usr/bin/dracut", "--version"], env)
    if not re.fullmatch(r"dracut 103(?:[-.][A-Za-z0-9_.+-]+)?", version):
        raise BuildError("This builder has only been reviewed for dracut 103")
    if command(["/usr/sbin/getenforce"], env) != "Disabled":
        raise BuildError("This initial payload version requires SELinux Disabled")
    fips = Path("/proc/sys/crypto/fips_enabled")
    if fips.exists() and fips.read_text().strip() != "0":
        raise BuildError("FIPS operating mode has not been reviewed for this payload")
    stage = work / "builder"
    stage.mkdir(mode=0o700)
    (stage / "conf").mkdir(mode=0o700)
    (stage / "tmp").mkdir(mode=0o700)
    vendor = Path("/usr/lib/dracut/dracut.conf.d")
    vendor_names = sorted(p.name for p in vendor.glob("*.conf"))
    for name in vendor_names:
        if not SAFE_NAME.fullmatch(name):
            raise BuildError("Unsupported vendor configuration filename")
        (stage / "conf" / name).write_bytes(b"")
    providers = sorted({str(p.resolve()) for base in (Path("/usr/lib64"), Path("/lib64"))
                        for sub in ("", "tls/", "x86_64/", "tls/x86_64/")
                        for name in ("legacy.so", "fips.so")
                        if (p := base / sub / "ossl-modules" / name).is_file()})
    if not any(Path(p).name == "legacy.so" for p in providers):
        raise BuildError("OpenSSL legacy provider not found in reviewed library paths")
    source_hashes = {}
    for source in (*SOURCE_FILES, *providers):
        path = Path(source)
        info = path.stat()
        if info.st_uid != 0 or info.st_mode & 0o022 or not stat.S_ISREG(info.st_mode):
            raise BuildError("Untrusted source permissions: " + source)
        source_hashes[source] = digest(path.read_bytes())
    packages = command(["/usr/bin/rpm", "-q", "dracut", "systemd", "cryptsetup", "openssl-libs", "device-mapper"], env).splitlines()
    raw = stage / "raw.cpio"
    argv = dracut_argv(stage, raw, args.kernel, providers)
    # No inherited initdir/dracut variables: the outer image may contain secrets.
    command(argv, clean_env(stage / "tmp"), timeout=300)
    if vendor_names != sorted(p.name for p in vendor.glob("*.conf")):
        raise BuildError("Vendor configuration set changed during construction")
    for source, expected in source_hashes.items():
        if digest(Path(source).read_bytes()) != expected:
            raise BuildError("Source changed during construction")
    if raw.stat().st_size > MAX_BYTES:
        raise BuildError("Payload exceeds size limit")
    generated = parse_newc(raw.read_bytes(), allow_generated_setuid=True)
    normalized_permissions = [
        {"path": name, "from": "4755", "to": "0755", "content_sha256": digest(entry.data)}
        for name, entry in sorted(generated.items()) if entry.mode & stat.S_ISUID
    ]
    entries = normalize_generated(generated)
    validate_payload(entries)
    copied_hashes = verify_installed_bytes(entries, source_hashes)
    metadata = {"schema": 1, "purpose": "standard-dracut-shutdown-tools-only",
                "kernel": args.kernel, "dracut": version, "packages": packages,
                "modules": sorted(MODULES), "source_sha256": source_hashes,
                "copied_elf_sha256": copied_hashes,
                "normalized_permissions": normalized_permissions,
                "standard_systemd_conf_sha256": digest(entries[SYSTEMD_CONFIG].data) if SYSTEMD_CONFIG in entries else None,
                "providers": providers, "selinux": "Disabled",
                "proof_limit": "Build and static verification only; no shutdown or memory-wipe proof"}
    entries["etc/v56-exitrd"] = Entry("etc/v56-exitrd", stat.S_IFDIR | 0o700)
    entries[METADATA] = Entry(METADATA, stat.S_IFREG | 0o600, (json.dumps(metadata, sort_keys=True, indent=2) + "\n").encode())
    checksums = "".join(f"{digest(e.data)}  {e.name}\n" for e in sorted(entries.values(), key=lambda e: e.name) if stat.S_ISREG(e.mode))
    entries[CHECKSUMS] = Entry(CHECKSUMS, stat.S_IFREG | 0o600, checksums.encode())
    archive = pack_newc(entries)
    validate_payload(parse_newc(archive))
    metadata["archive_sha256"] = digest(archive)
    metadata["archive_bytes"] = len(archive)
    metadata["regular_files"] = sum(stat.S_ISREG(e.mode) for e in entries.values())
    metadata["checksums_path"] = CHECKSUMS
    metadata["symlinks"] = {n: e.data.decode("ascii") for n, e in entries.items() if stat.S_ISLNK(e.mode)}
    # Publication is exclusive. The caller only accepts the pair after exit 0.
    with output.open("xb") as stream:
        stream.write(archive)
    with manifest.open("x", encoding="utf-8") as stream:
        json.dump(metadata, stream, sort_keys=True, indent=2)
        stream.write("\n")
    print("PAYLOAD_STRUMENTI_VERIFICATO " + metadata["archive_sha256"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    build_parser = sub.add_parser("build")
    for option in ("work", "output", "manifest", "kernel"):
        build_parser.add_argument("--" + option, required=True)
    args = parser.parse_args()
    try:
        build(args)
    except (BuildError, OSError, ValueError, UnicodeError, subprocess.SubprocessError) as exc:
        print("PAYLOAD_NON_CREATO: " + str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
