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

FILES = {'payload-builder.py': '#!/usr/bin/python3\n"""Build a clean, uncompressed dracut-103 shutdown payload in noswap tmpfs.\n\nThis builds tools only. It never activates an image, runs shutdown, or opens a\nvolume. The archive verifier is pure Python and never extracts its input.\nReviewed upstream: dracut-ng tag 103 dracut.sh, dracut-init.sh and modules\n99base, 99shutdown, 90dm, 95udev-rules, 90crypt (provider selection only).\n"""\n\nimport argparse\nfrom bisect import bisect_left\nfrom collections import deque\nimport hashlib\nimport json\nimport os\nimport posixpath\nfrom pathlib import Path, PurePosixPath\nimport re\nimport resource\nimport signal\nimport stat\nimport struct\nimport subprocess\nimport sys\nimport time\nfrom dataclasses import dataclass, replace\n\n\nclass BuildError(Exception):\n    pass\n\n\nclass UntraversablePath(BuildError):\n    """The kernel could not traverse an intermediate pathname component."""\n\n\nMODULES = {"base", "shutdown", "dm", "udev-rules"}\nREQUIRED = ("bin/sh", "shutdown", "usr/sbin/cryptsetup", "usr/sbin/dmsetup",\n            "usr/bin/mount", "usr/bin/umount", "usr/bin/mountpoint",\n            "usr/bin/findmnt", "usr/bin/grep", "usr/bin/ls", "usr/bin/rm", "usr/bin/mkdir", "usr/bin/rmdir",\n            "usr/bin/mktemp", "usr/bin/readlink", "usr/bin/cpio",\n            "usr/bin/sha256sum", "usr/bin/cat", "usr/bin/stat", "usr/bin/sleep",\n            "usr/bin/timeout", "usr/sbin/losetup", "usr/sbin/poweroff",\n            "usr/sbin/reboot", "usr/sbin/halt")\nEXTRA_TOOLS = "cryptsetup cpio sha256sum mountpoint findmnt grep rmdir mktemp"\nCHECKSUMS = "etc/v56-exitrd/SHA256SUMS"\nMETADATA = "etc/v56-exitrd/metadata.json"\nEMERGENCY_POLICY = "etc/cmdline.d/00-v56-exitrd.conf"\nEMERGENCY_CONTENT = b"rd.shell=0 rd.emergency=poweroff\\n"\nSYSTEMD_CONFIG = "etc/conf.d/systemd.conf"\n# dracut 103 generates these four literal assignments even when only\n# udev-rules is included. Check the bytes; never source this configuration.\nSYSTEMD_CONFIGURATIONS = {\n    (f\'systemdutildir="{util_dir}"\\n\'\n     f\'systemdsystemunitdir="{unit_dir}"\\n\'\n     \'systemdsystemconfdir="/etc/systemd/system"\\n\'\n     \'systemdnetworkconfdir="/etc/systemd/network"\\n\').encode("ascii"): util_dir\n    for util_dir in ("/lib/systemd", "/usr/lib/systemd")\n    for unit_dir in ("/lib/systemd/system", "/usr/lib/systemd/system")\n}\nCHAR_DEVICES = {"dev/null": (1, 3), "dev/kmsg": (1, 11),\n                "dev/console": (5, 1), "dev/random": (1, 8), "dev/urandom": (1, 9)}\nMAX_BYTES = 128 * 1024 * 1024\nMAX_ENTRIES = 12000\nMAX_SYMLINK_BYTES = 4095  # A 4 KiB tmpfs page also holds the terminating NUL.\nALLOWED_RAM_ROOTS = (Path("/run/v56-exitrd-build-r3"), Path("/run/datashur-maint/tmp"))\nGENERATED_SETUID_MOUNTS = frozenset({"usr/bin/mount", "usr/bin/umount"})\nSAFE_NAME = re.compile(r"[A-Za-z0-9_+.,:@=-]+\\Z")\nSOURCE_FILES = (\n    "/usr/bin/dracut", "/usr/lib/dracut/dracut-init.sh",\n    "/usr/lib/dracut/dracut-functions.sh",\n    "/usr/lib/dracut/modules.d/99base/module-setup.sh",\n    "/usr/lib/dracut/modules.d/99base/dracut-lib.sh",\n    "/usr/lib/dracut/modules.d/99base/dracut-dev-lib.sh",\n    "/usr/lib/dracut/modules.d/99shutdown/module-setup.sh",\n    "/usr/lib/dracut/modules.d/99shutdown/shutdown.sh",\n    "/usr/lib/dracut/modules.d/90dm/module-setup.sh",\n    "/usr/lib/dracut/modules.d/90dm/dm-shutdown.sh",\n    "/usr/lib/dracut/modules.d/95udev-rules/module-setup.sh",\n)\n\n\n@dataclass(frozen=True)\nclass Entry:\n    name: str\n    mode: int\n    data: bytes = b""\n    rdevmajor: int = 0\n    rdevminor: int = 0\n\n\ndef digest(data):\n    return hashlib.sha256(data).hexdigest()\n\n\ndef canonical_name(name):\n    if name in (".", "./"):\n        return "."\n    if name.startswith("./"):\n        name = name[2:]\n    parts = name.split("/")\n    if not name or name.startswith("/") or any(p in ("", ".", "..") or not SAFE_NAME.fullmatch(p) for p in parts):\n        raise BuildError("Unsafe or unsupported archive pathname")\n    return name\n\n\ndef reviewed_generated_setuid_mount(name, mode, content):\n    # Fedora\'s installed utilities can be setuid. The root-only shutdown\n    # environment needs their executable bytes, not setuid privileges.\n    return (name in GENERATED_SETUID_MOUNTS\n            and mode == stat.S_IFREG | 0o4755\n            and content.startswith(b"\\x7fELF"))\n\n\ndef parse_newc(data, *, allow_generated_setuid=False):\n    """Strict one-archive newc parser; no filesystem access or extraction."""\n    if len(data) > MAX_BYTES:\n        raise BuildError("Payload exceeds size limit")\n    entries, pos = {}, 0\n    while True:\n        if pos + 110 > len(data) or data[pos:pos + 6] != b"070701":\n            raise BuildError("Expected a single uncompressed newc archive")\n        fields = [data[pos + 6 + i * 8:pos + 14 + i * 8] for i in range(13)]\n        if any(not re.fullmatch(rb"[0-9A-Fa-f]{8}", field) for field in fields):\n            raise BuildError("Invalid newc header")\n        values = [int(field, 16) for field in fields]\n        _, mode, uid, gid, nlink, _, size, _, _, rmaj, rmin, namesize, check = values\n        if not 1 <= namesize <= 4096 or check or uid or gid:\n            raise BuildError("Unexpected newc ownership, name length or checksum")\n        pos += 110\n        rawname = data[pos:pos + namesize]\n        if len(rawname) != namesize or not rawname.endswith(b"\\0") or b"\\0" in rawname[:-1]:\n            raise BuildError("Malformed newc pathname")\n        try:\n            name = rawname[:-1].decode("ascii")\n        except UnicodeDecodeError as exc:\n            raise BuildError("Non-ASCII archive pathname") from exc\n        pos = (pos + namesize + 3) & ~3\n        if pos + size > len(data):\n            raise BuildError("Truncated newc member")\n        content = data[pos:pos + size]\n        pos = (pos + size + 3) & ~3\n        if name == "TRAILER!!!":\n            if size or any(data[pos:]):\n                raise BuildError("Unexpected data after newc trailer")\n            return entries\n        name = canonical_name(name)\n        if name in entries or len(entries) >= MAX_ENTRIES:\n            raise BuildError("Duplicate pathname or excessive archive members")\n        kind = stat.S_IFMT(mode)\n        if kind not in (stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK, stat.S_IFCHR):\n            raise BuildError("Unsupported archive object")\n        if kind != stat.S_IFDIR and nlink != 1:\n            raise BuildError("Hard-linked archive members are not supported")\n        if kind in (stat.S_IFDIR, stat.S_IFCHR) and content:\n            raise BuildError("Unexpected object content")\n        if mode & (stat.S_ISUID | stat.S_ISGID):\n            if not (allow_generated_setuid\n                    and reviewed_generated_setuid_mount(name, mode, content)):\n                raise BuildError(f"Privileged mode bits in payload: {name} "\n                                 f"(mode {stat.S_IMODE(mode):04o})")\n        entries[name] = Entry(name, mode, content, rmaj, rmin)\n\n\ndef pack_newc(entries):\n    output = bytearray()\n    for ino, entry in enumerate(list(sorted(entries.values(), key=lambda e: e.name)) + [Entry("TRAILER!!!", 0)], 1):\n        name = entry.name.encode("ascii") + b"\\0"\n        nlink = 2 if stat.S_ISDIR(entry.mode) else 1\n        fields = (ino, entry.mode, 0, 0, nlink, 0, len(entry.data), 0, 0,\n                  entry.rdevmajor, entry.rdevminor, len(name), 0)\n        output.extend(b"070701" + b"".join(f"{v:08x}".encode() for v in fields))\n        output.extend(name)\n        output.extend(b"\\0" * (-len(output) % 4))\n        output.extend(entry.data)\n        output.extend(b"\\0" * (-len(output) % 4))\n    output.extend(b"\\0" * (-len(output) % 512))\n    if len(output) > MAX_BYTES:\n        raise BuildError("Payload exceeds size limit")\n    return bytes(output)\n\n\ndef implicit_directory(sorted_names, directory):\n    # cpio --make-directories creates each ancestor of an archived member.\n    prefix = directory + "/"\n    index = bisect_left(sorted_names, prefix)\n    return index < len(sorted_names) and sorted_names[index].startswith(prefix)\n\n\ndef resolve_entry(entries, name, allow_missing=False, *, sorted_names=None):\n    """Resolve links inside the archive, with no host-filesystem resolution."""\n    pending, resolved, visits = deque(name.lstrip("/").split("/")), [], 0\n    while pending:\n        component = pending.popleft()\n        if component in ("", "."):\n            continue\n        if component == "..":\n            if not resolved:\n                raise BuildError("Archive symlink escapes its root")\n            # Lexical normalization alone would turn missing/../bash into bash.\n            # Lookup must first reach the directory it is about to leave.\n            directory = "/".join(resolved)\n            if directory not in entries:\n                if sorted_names is None:\n                    sorted_names = sorted(entries)\n                if not implicit_directory(sorted_names, directory):\n                    raise UntraversablePath("Archive path traverses a missing directory: " + directory)\n            resolved.pop()\n            continue\n        candidate = "/".join(resolved + [component])\n        entry = entries.get(candidate)\n        if entry and stat.S_ISLNK(entry.mode):\n            visits += 1\n            if visits > 40:\n                raise BuildError("Archive symlink cycle")\n            if len(entry.data) > MAX_SYMLINK_BYTES:\n                raise BuildError("Archive symlink target is too long")\n            try:\n                target = entry.data.decode("ascii")\n            except UnicodeDecodeError as exc:\n                raise BuildError("Non-ASCII link target") from exc\n            if not target or "\\0" in target or "\\n" in target or "\\\\" in target:\n                raise BuildError("Invalid link target")\n            if target.startswith("/"):\n                resolved = []\n            pending.extendleft(reversed(target.split("/")))\n        else:\n            if entry and pending and not stat.S_ISDIR(entry.mode):\n                raise UntraversablePath("Archive path traverses a non-directory: " + candidate)\n            resolved.append(component)\n    result = "/".join(resolved)\n    if result not in entries and not allow_missing:\n        raise BuildError("Missing link target or dependency: " + name)\n    return result\n\n\ndef normalize_generated(entries):\n    """Remove unnecessary host loader input, normalize account metadata."""\n    result = dict(entries)\n    for name in list(result):\n        entry = result[name]\n        if entry.mode & (stat.S_ISUID | stat.S_ISGID):\n            if not reviewed_generated_setuid_mount(name, entry.mode, entry.data):\n                raise BuildError("Unexpected privileged generated member: " + name)\n            result[name] = replace(entry, mode=entry.mode & ~stat.S_ISUID)\n        if name == "etc/ld.so.conf" or name.startswith("etc/ld.so.conf.d/"):\n            del result[name]\n    if "etc/passwd" in result:\n        result["etc/passwd"] = replace(result["etc/passwd"], data=b"root:*:0:0::/root:/bin/sh\\nnobody:*:65534:65534::/:/sbin/nologin\\n")\n    if "etc/group" in result:\n        clean = []\n        for line in result["etc/group"].data.decode("ascii").splitlines():\n            fields = line.split(":")\n            if len(fields) != 4 or not re.fullmatch(r"[a-z_][a-z0-9_-]*", fields[0]) or not fields[2].isdigit():\n                raise BuildError("Unexpected generated group record")\n            clean.append(f"{fields[0]}:*:{fields[2]}:")\n        result["etc/group"] = replace(result["etc/group"], data=("\\n".join(clean) + "\\n").encode())\n    if EMERGENCY_POLICY in result:\n        raise BuildError("Unexpected pre-existing shutdown policy")\n    result[EMERGENCY_POLICY] = Entry(EMERGENCY_POLICY, stat.S_IFREG | 0o600, EMERGENCY_CONTENT)\n    if "log" in result and (not stat.S_ISDIR(result["log"].mode) or result["log"].data):\n        raise BuildError("Unexpected existing log entry")\n    result["log"] = Entry("log", stat.S_IFDIR | 0o700)\n    # Absolute links would escape the staging directory before chroot. Resolve\n    # them in the archive\'s namespace, then retain only relative links.\n    sorted_names = sorted(result)\n    for name, entry in list(result.items()):\n        if stat.S_ISLNK(entry.mode):\n            target = resolve_entry(result, name, allow_missing=True, sorted_names=sorted_names)\n            relative = posixpath.relpath(target, posixpath.dirname(name) or ".")\n            result[name] = replace(entry, data=relative.encode("ascii"))\n    return result\n\n\ndef validate_standard_systemd_config(entries):\n    entry = entries.get(SYSTEMD_CONFIG)\n    if entry is None:\n        return\n    if not stat.S_ISREG(entry.mode):\n        raise BuildError("Generated systemd.conf must be a regular file")\n    util_dir = SYSTEMD_CONFIGURATIONS.get(entry.data)\n    if util_dir is None:\n        raise BuildError("Generated systemd.conf differs from the four reviewed directory assignments")\n    daemon = entries[resolve_entry(entries, util_dir + "/systemd-udevd")]\n    if (not stat.S_ISREG(daemon.mode) or not daemon.mode & 0o111\n            or not daemon.data.startswith(b"\\x7fELF")):\n        raise BuildError("Generated systemd.conf does not point to the included systemd-udevd ELF")\n\n\ndef non_directory_descendants(entries, sorted_names):\n    """Collect only invalid members, preserving validation in archive order."""\n    blocked = set()\n    for name in sorted_names:\n        if name in blocked or stat.S_ISDIR(entries[name].mode):\n            continue\n        if name == ".":\n            return set(sorted_names)\n        # All descendants form a contiguous range. Skip blocked ancestors\n        # above so each invalid name is visited only once in this loop.\n        prefix = name + "/"\n        index = bisect_left(sorted_names, prefix)\n        while index < len(sorted_names) and sorted_names[index].startswith(prefix):\n            blocked.add(sorted_names[index])\n            index += 1\n    return blocked\n\n\ndef validate_paths(entries, *, sorted_names=None):\n    if sorted_names is None:\n        sorted_names = sorted(entries)\n    validate_standard_systemd_config(entries)\n    blocked = non_directory_descendants(entries, sorted_names)\n    allowed_roots = {"bin", "sbin", "lib", "lib64", "usr", "etc", "var", "run", "dev", "proc", "sys", "sysroot", "root", "tmp", "oldroot", "oldsys", "log"}\n    etc_files = {"etc/passwd", "etc/group", "etc/mtab", "etc/os-release", "etc/initrd-release", "etc/ld.so.cache", "etc/fstab", METADATA, CHECKSUMS, EMERGENCY_POLICY, SYSTEMD_CONFIG}\n    forbidden_parts = {"luks", "secret.key", "header.img", "crypttab", "shadow", "gshadow", "machine-id", "ssh", "gnupg", ".ssh", ".gnupg"}\n    for name, entry in entries.items():\n        kind = stat.S_IFMT(entry.mode)\n        if entry.mode & (stat.S_ISUID | stat.S_ISGID):\n            raise BuildError("Privileged mode bits in final payload: " + name)\n        if name == ".":\n            if kind != stat.S_IFDIR:\n                raise BuildError("Archive root is not a directory")\n            continue\n        if name in blocked:\n            raise BuildError("Archive member has a non-directory ancestor: " + name)\n        parts = name.split("/")\n        if set(parts) & forbidden_parts or parts[0] == "home" or (parts[0] == "root" and len(parts) > 1):\n            raise BuildError("Forbidden sensitive pathname: " + name)\n        if parts[0] not in allowed_roots and name not in ("init", "shutdown"):\n            raise BuildError("Unexpected top-level archive member: " + name)\n        if kind == stat.S_IFCHR:\n            if CHAR_DEVICES.get(name) != (entry.rdevmajor, entry.rdevminor):\n                raise BuildError("Unexpected device node")\n        elif entry.rdevmajor or entry.rdevminor:\n            raise BuildError("Unexpected device numbers")\n        if kind in (stat.S_IFREG, stat.S_IFLNK):\n            if parts[0] in {"dev", "run", "proc", "sys", "sysroot", "oldroot", "oldsys", "tmp", "root", "log"}:\n                raise BuildError("Runtime or user data in payload: " + name)\n            if parts[0] == "etc" and name not in etc_files and not name.startswith("etc/udev/rules.d/"):\n                raise BuildError("Unexpected host configuration: " + name)\n            if parts[0] == "var" and not (name.startswith("var/lib/dracut/") or name in ("var/run", "var/lock", "var/log")):\n                raise BuildError("Unexpected state in payload: " + name)\n        if kind == stat.S_IFREG:\n            if entry.data.startswith((b"LUKS\\xba\\xbe", b"SKUL\\xba\\xbe")):\n                raise BuildError("LUKS header material in payload")\n            if name == "etc/fstab" and entry.data.strip():\n                raise BuildError("Nonempty fstab in clean payload")\n            if name == EMERGENCY_POLICY and entry.data != EMERGENCY_CONTENT:\n                raise BuildError("Shutdown emergency policy differs from reviewed content")\n            if entry.mode & 0o022:\n                raise BuildError("Writable-by-others payload file")\n        if kind == stat.S_IFLNK:\n            if entry.data.startswith(b"/"):\n                raise BuildError("Absolute link remains in payload")\n            target = resolve_entry(entries, name, allow_missing=True, sorted_names=sorted_names)\n            if name == "etc/mtab" and target == "proc/self/mounts":\n                continue\n            if name in ("var/run", "var/lock") and target in ("run", "run/lock"):\n                continue\n            if name == "var/log" and target == "run/log":\n                continue\n            if target not in entries and not implicit_directory(sorted_names, target):\n                raise BuildError("Dangling archive symlink: " + name)\n\n\n\ndef elf_dependencies(data, *, shared_object=False, loader=False):\n    """Read x86_64 ELF interpreter/DT_NEEDED; never execute a copied binary."""\n    if not data.startswith(b"\\x7fELF"):\n        if loader or shared_object:\n            raise BuildError("ELF dependency must contain ELF data")\n        return None, [], []\n    if len(data) < 64 or data[4:6] != b"\\x02\\x01" or struct.unpack_from("<H", data, 18)[0] != 62:\n        raise BuildError("Unsupported or malformed ELF in payload")\n    if shared_object and struct.unpack_from("<H", data, 16)[0] != 3:  # ET_DYN\n        raise BuildError("ELF dependency is not a shared object")\n    if loader and struct.unpack_from("<H", data, 16)[0] not in (2, 3):  # ET_EXEC or ET_DYN\n        raise BuildError("ELF interpreter is not loadable")\n    entrypoint = struct.unpack_from("<Q", data, 24)[0]\n    executable_entry = False\n    phoff = struct.unpack_from("<Q", data, 32)[0]\n    phentsize, phnum = struct.unpack_from("<HH", data, 54)\n    if phentsize != 56 or phnum > 128 or phoff + phnum * phentsize > len(data):\n        raise BuildError("Invalid ELF program headers")\n    loads, dynamic, dynamic_mapping, interp = [], None, None, None\n    for i in range(phnum):\n        kind, flags, offset, vaddr, _, size, memsize, _ = struct.unpack_from("<IIQQQQQQ", data, phoff + i * 56)\n        if offset + size > len(data):\n            raise BuildError("Truncated ELF segment")\n        if kind == 1:\n            if (loader or shared_object) and size > memsize:\n                raise BuildError("ELF dependency has an invalid loadable segment")\n            if flags & 1 and vaddr <= entrypoint < vaddr + size:\n                executable_entry = True\n            loads.append((vaddr, size, offset))\n        elif kind == 2:\n            if shared_object and dynamic is not None:\n                raise BuildError("ELF shared object has multiple dynamic segments")\n            dynamic = data[offset:offset + size]\n            dynamic_mapping = vaddr, size, offset\n        elif kind == 3:\n            name = data[offset:offset + size]\n            if (interp is not None or not name.startswith(b"/") or not name.endswith(b"\\0")\n                    or b"\\0" in name[:-1]):\n                raise BuildError("Invalid ELF interpreter path")\n            interp = name[:-1].decode("ascii")\n    if loader and not executable_entry:\n        raise BuildError("ELF interpreter lacks a file-backed executable entry point")\n    if shared_object:\n        if not any(size for _, size, _ in loads) or not dynamic:\n            raise BuildError("ELF shared object lacks loadable or dynamic metadata")\n        dynaddr, dynsize, dynoffset = dynamic_mapping\n        if not any(vaddr <= dynaddr and dynaddr + dynsize <= vaddr + size\n                   and dynoffset == offset + dynaddr - vaddr\n                   for vaddr, size, offset in loads):\n            raise BuildError("ELF shared object\'s dynamic metadata is not loadable")\n    needed, search_offsets, straddr, strsize = [], [], None, None\n    terminated = False\n    if dynamic:\n        if len(dynamic) % 16:\n            raise BuildError("Invalid ELF dynamic section")\n        for offset in range(0, len(dynamic), 16):\n            tag, value = struct.unpack_from("<qQ", dynamic, offset)\n            if tag == 0:\n                terminated = True\n                break\n            if shared_object and tag == 0x6FFFFFFB and value & 0x08000000:  # DT_FLAGS_1 / DF_1_PIE\n                raise BuildError("ELF dependency is a PIE executable")\n            if tag == 1:\n                needed.append(value)\n            elif tag == 5:\n                straddr = value\n            elif tag == 10:\n                strsize = value\n            elif tag in (15, 29):\n                search_offsets.append(value)\n    if shared_object and not terminated:\n        raise BuildError("ELF shared object\'s dynamic metadata lacks DT_NULL")\n    if not needed and not search_offsets:\n        return interp, [], []\n    strings = None\n    if straddr is not None and strsize is not None:\n        for vaddr, size, offset in loads:\n            if vaddr <= straddr and straddr + strsize <= vaddr + size:\n                strings = data[offset + straddr - vaddr:offset + straddr - vaddr + strsize]\n                break\n    if strings is None:\n        raise BuildError("ELF dependency string table is absent")\n    def string_at(offset):\n        end = strings.find(b"\\0", offset)\n        if end < 0:\n            raise BuildError("Unterminated ELF dependency")\n        return strings[offset:end].decode("ascii")\n    names = []\n    for offset in needed:\n        name = string_at(offset)\n        if not SAFE_NAME.fullmatch(name):\n            raise BuildError("Unsupported ELF dependency path")\n        names.append(name)\n    search_paths = [part for offset in search_offsets for part in string_at(offset).split(":")]\n    return interp, names, search_paths\n\n\ndef validate_payload(entries):\n    sorted_names = sorted(entries)\n    validate_paths(entries, sorted_names=sorted_names)\n    log = entries.get("log")\n    if log is None or not stat.S_ISDIR(log.mode):\n        raise BuildError("Shutdown log directory absent or invalid")\n    policy = entries.get(EMERGENCY_POLICY)\n    if policy is None:\n        raise BuildError("Shutdown emergency policy absent")\n    if not stat.S_ISREG(policy.mode) or policy.data != EMERGENCY_CONTENT:\n        raise BuildError("Shutdown emergency policy must be a regular file with reviewed content")\n    # dracut 103 supplies both readers from one byte-verified multicall ELF.\n    util = entries.get("usr/bin/dracut-util")\n    if (util is None or not stat.S_ISREG(util.mode) or not util.mode & 0o111\n            or not util.data.startswith(b"\\x7fELF")):\n        raise BuildError("Invalid dracut shutdown policy utility")\n    for command in ("dracut-getarg", "dracut-getargs"):\n        reader = resolve_entry(entries, "usr/bin/" + command, sorted_names=sorted_names)\n        # 99shutdown/shutdown.sh searches /usr/sbin before /usr/bin.\n        first = resolve_entry(entries, "usr/sbin/" + command, allow_missing=True, sorted_names=sorted_names)\n        if reader != util.name or (first in entries and first != util.name):\n            raise BuildError("Invalid dracut shutdown policy reader: " + command)\n    for name in REQUIRED:\n        target = entries[resolve_entry(entries, name, sorted_names=sorted_names)]\n        if not stat.S_ISREG(target.mode) or not target.mode & 0o111 or not target.data:\n            raise BuildError("Required executable absent: " + name)\n        # shutdown.sh searches /usr/sbin before /usr/bin for unqualified commands.\n        if name.startswith("usr/bin/"):\n            first = resolve_entry(entries, "usr/sbin/" + name.removeprefix("usr/bin/"),\n                                  allow_missing=True, sorted_names=sorted_names)\n            earlier = entries.get(first)\n            if (earlier is not None and stat.S_ISREG(earlier.mode)\n                    and earlier.mode & 0o111 and earlier.data != target.data):\n                raise BuildError("Different executable earlier in shutdown PATH: " + name)\n    for name in ("lib/dracut-lib.sh", "lib/dracut-dev-lib.sh", "lib/dracut/modules.txt", "var/lib/dracut/hooks/shutdown/25-dm-shutdown.sh"):\n        target = entries[resolve_entry(entries, name, sorted_names=sorted_names)]\n        if not stat.S_ISREG(target.mode) or not target.data:\n            raise BuildError("Required dracut component absent: " + name)\n    modentry = entries[resolve_entry(entries, "lib/dracut/modules.txt")]\n    if set(modentry.data.decode("ascii").split()) != MODULES:\n        raise BuildError("Unexpected dracut module set")\n    checked_loaders = set()\n    for entry in entries.values():\n        if not stat.S_ISREG(entry.mode):\n            continue\n        interp, needed, search_paths = elf_dependencies(entry.data)\n        if interp and interp not in checked_loaders:\n            dependency = entries[resolve_entry(entries, interp, sorted_names=sorted_names)]\n            if not stat.S_ISREG(dependency.mode) or not dependency.mode & 0o111:\n                raise BuildError("ELF loader is not an executable regular file")\n            elf_dependencies(dependency.data, loader=True)\n            checked_loaders.add(interp)\n        for soname in needed:\n            library_paths = []\n            for path in search_paths:\n                origin = "/" + str(PurePosixPath(entry.name).parent)\n                expanded = path.replace("${ORIGIN}", origin).replace("$ORIGIN", origin)\n                if not expanded.startswith("/") or "$" in expanded or not expanded:\n                    raise BuildError("Unsupported dynamic-library search path")\n                library_paths.append(expanded)\n            library_paths.extend(("/usr/lib64", "/lib64", "/usr/lib", "/lib"))\n            found = False\n            for directory in library_paths:\n                try:\n                    candidate = resolve_entry(entries, directory + "/" + soname, allow_missing=True,\n                                              sorted_names=sorted_names)\n                except UntraversablePath:\n                    continue  # The loader can still use a later search directory.\n                if candidate in entries and stat.S_ISREG(entries[candidate].mode):\n                    library = entries[candidate]\n                    # Reuse the same architecture/header checks even when the\n                    # dependency precedes its own iteration through entries.\n                    elf_dependencies(library.data, shared_object=True)\n                    found = True\n                    break\n            if not found:\n                raise BuildError(f"Unresolved ELF dependency {soname} in {entry.name}. "\n                                 "Checked embedded search paths and standard library directories; "\n                                 "ld.so.cache-only resolution is unsupported.")\n\n\ndef installed_elf_digest(path):\n    info = path.stat()\n    if info.st_uid != 0 or info.st_mode & 0o022 or not stat.S_ISREG(info.st_mode):\n        raise BuildError("Untrusted copied executable source")\n    return digest(path.read_bytes())\n\n\ndef verify_installed_bytes(entries, source_hashes, provider_paths=()):\n    """Ensure standard shutdown scripts and copied ELF bytes were not patched."""\n    scripts = {\n        "shutdown": "/usr/lib/dracut/modules.d/99shutdown/shutdown.sh",\n        "lib/dracut-lib.sh": "/usr/lib/dracut/modules.d/99base/dracut-lib.sh",\n        "lib/dracut-dev-lib.sh": "/usr/lib/dracut/modules.d/99base/dracut-dev-lib.sh",\n        "var/lib/dracut/hooks/shutdown/25-dm-shutdown.sh": "/usr/lib/dracut/modules.d/90dm/dm-shutdown.sh",\n    }\n    for destination, source in scripts.items():\n        entry = entries[resolve_entry(entries, destination)]\n        if digest(entry.data) != source_hashes[source]:\n            raise BuildError("Standard shutdown component differs from installed source")\n    for lookup, source in provider_paths:\n        entry = entries[resolve_entry(entries, lookup)]\n        if not stat.S_ISREG(entry.mode) or digest(entry.data) != source_hashes[source]:\n            raise BuildError("Payload OpenSSL provider differs from installed source")\n    copied = {}\n    interpreters = set()\n    for entry in entries.values():\n        if not stat.S_ISREG(entry.mode) or not entry.data.startswith(b"\\x7fELF"):\n            continue\n        source = Path("/" + entry.name)\n        if entry.name == "usr/bin/dracut-util":\n            source = Path("/usr/lib/dracut/dracut-util")\n        expected = installed_elf_digest(source)\n        if digest(entry.data) != expected:\n            raise BuildError("Copied executable differs from installed source: " + entry.name)\n        copied[str(source)] = expected\n        # Only consult host interpreter paths named by byte-verified host ELFs.\n        interp, _, _ = elf_dependencies(entry.data)\n        if interp:\n            interpreters.add(interp)\n    # A required name may be a symlink to a different, genuine host binary.\n    for name in REQUIRED:\n        source = "/" + name\n        if name == "shutdown" or source in copied:\n            continue  # Script or regular ELF already checked at this exact name.\n        target = entries[resolve_entry(entries, name)]\n        if name == "bin/sh" and target.name in ("bin/bash", "usr/bin/bash"):\n            source = "/" + target.name  # dracut 103\'s base module can create sh -> bash.\n        if not target.data.startswith(b"\\x7fELF") or digest(target.data) != installed_elf_digest(Path(source)):\n            raise BuildError("Required command differs from installed source: " + name)\n    for interp in interpreters:\n        target = entries[resolve_entry(entries, interp)]\n        if digest(target.data) != installed_elf_digest(Path(interp)):\n            raise BuildError("ELF interpreter differs from installed loader: " + interp)\n    return copied\n\n\ndef clean_env(work):\n    return {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C", "LANG": "C", "HOME": "/", "TMPDIR": str(work)}\n\n\ndef run_waitable(argv, **kwargs):\n    # With SIGCHLD ignored the kernel can discard the exit status before waitpid.\n    previous = signal.signal(signal.SIGCHLD, signal.SIG_DFL)\n    try:\n        return subprocess.run(argv, **kwargs)\n    finally:\n        signal.signal(signal.SIGCHLD, previous)\n\n\ndef command(argv, env, timeout=30):\n    result = run_waitable(argv, env=env, cwd="/", stdin=subprocess.DEVNULL,\n                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False)\n    if result.returncode:\n        raise BuildError("Required command failed: " + argv[0])\n    return result.stdout.decode("utf-8", errors="strict").strip()\n\n\ndef run_dracut(argv, env, *, supervised=False, timeout=300):\n    """Run the nested build. Its detailed diagnostics are in dracut.log."""\n    streams = dict(env=env, cwd="/", stdin=subprocess.DEVNULL,\n                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n    if supervised:\n        # Keep the workers in the trial controller\'s group for cleanup.\n        run_waitable(argv, **streams, timeout=timeout, check=True)\n        return\n\n    # Direct dracut owns its group. Record cancellation until the child is reaped.\n    interrupted = None\n    def cancel(signum, frame):\n        nonlocal interrupted\n        interrupted = signum\n\n    previous = {}\n    try:\n        # Keep the group leader waitable, including with an inherited SIG_IGN.\n        previous[signal.SIGCHLD] = signal.signal(signal.SIGCHLD, signal.SIG_DFL)\n        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):\n            previous[sig] = signal.signal(sig, cancel)\n        proc = subprocess.Popen(argv, **streams, start_new_session=True)\n        try:\n            deadline = time.monotonic() + timeout\n            while interrupted is None:\n                status = os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)\n                if status is not None:\n                    if status.si_code != os.CLD_EXITED or status.si_status != 0:\n                        raise BuildError("Nested dracut failed")\n                    break\n                remaining = deadline - time.monotonic()\n                if remaining <= 0:\n                    raise subprocess.TimeoutExpired(argv, timeout)\n                time.sleep(min(.05, remaining))\n        finally:\n            # Even a failed or exited shell can leave an archive worker alive.\n            # WNOWAIT reserves its PID through our final signal to the group.\n            try:\n                os.killpg(proc.pid, signal.SIGKILL)\n            except ProcessLookupError:\n                pass\n            finally:\n                proc.wait(timeout=5)\n    finally:\n        mask = signal.pthread_sigmask(signal.SIG_BLOCK, previous)\n        try:\n            for sig, handler in previous.items():\n                signal.signal(sig, handler)\n        finally:\n            signal.pthread_sigmask(signal.SIG_SETMASK, mask)\n    if interrupted is not None:\n        raise BuildError("Nested dracut interrupted by " + signal.Signals(interrupted).name)\n\n\ndef check_workdir(work, mountinfo=None):\n    if not work.is_absolute() or work.resolve() != work or not any(work == root or root in work.parents for root in ALLOWED_RAM_ROOTS):\n        raise BuildError("Work directory must be inside the designated /run RAM area")\n    for parent in (work, *work.parents):\n        info = parent.lstat()\n        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:\n            raise BuildError("Work directory ancestry must be root-owned and non-writable by others")\n    rows = (Path("/proc/self/mountinfo").read_text() if mountinfo is None else mountinfo).splitlines()\n    best = None\n    seen = set()\n    for row in rows:\n        before, after = row.split(" - ", 1)\n        left, right = before.split(), after.split()\n        point = Path(re.sub(r"\\\\([0-7]{3})", lambda m: chr(int(m[1], 8)), left[4]))\n        if point == work or point in work.parents:\n            if point in seen:\n                raise BuildError("Stacked mounts on work directory ancestry")\n            seen.add(point)\n            if best is None or len(str(point)) > len(str(best[0])):\n                best = point, right[0], set(left[5].split(",")), set(right[2].split(","))\n    if (best is None or best[1] != "tmpfs" or "rw" not in best[2]\n            or not {"rw", "noswap"} <= best[3]):\n        raise BuildError("Work directory is not on writable tmpfs with noswap")\n\n\ndef openssl_provider_paths():\n    # OpenSSL loads by the lookup name; the manifest records the source bytes.\n    return {str(path): str(path.resolve(strict=True))\n            for base in (Path("/usr/lib64"), Path("/lib64"))\n            for sub in ("", "tls/", "x86_64/", "tls/x86_64/")\n            for name in ("legacy.so", "fips.so")\n            if (path := base / sub / "ossl-modules" / name).is_file()}\n\n\ndef dracut_argv(work, raw, kernel, provider_paths):\n    return ["/usr/bin/dracut", "--conf", "/dev/null", "--confdir", str(work / "conf"),\n            "--modules", "base shutdown dm", "--no-hostonly", "--no-hostonly-cmdline",\n            "--no-hostonly-default-device", "--no-kernel", "--no-early-microcode",\n            "--nomdadmconf", "--nolvmconf", "--nofscks", "--no-uefi", "--no-compress",\n            "--nostrip", "--nohardlink", "--noprefix", "--tmpdir", str(work / "tmp"),\n            "--logfile", str(work / "dracut.log"), "--install",\n            EXTRA_TOOLS + " " + " ".join(provider_paths), str(raw), kernel]\n\n\ndef build(args):\n    if os.geteuid() != 0:\n        raise BuildError("The real build requires root; importing and pure tests do not")\n    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))\n    os.umask(0o077)\n    work, output, manifest = map(Path, (args.work, args.output, args.manifest))\n    check_workdir(work)\n    if args.kernel.startswith("-") or not re.fullmatch(r"[A-Za-z0-9_.+-]+", args.kernel):\n        raise BuildError("Invalid kernel version")\n    for destination in (output, manifest):\n        if destination.parent != work or not SAFE_NAME.fullmatch(destination.name) or destination.exists() or destination.is_symlink():\n            raise BuildError("Outputs must be new files directly inside the work directory")\n    if output == manifest:\n        raise BuildError("Archive and manifest must be separate")\n    env = clean_env(work)\n    version = command(["/usr/bin/dracut", "--version"], env)\n    if not re.fullmatch(r"dracut 103(?:[-.][A-Za-z0-9_.+-]+)?", version):\n        raise BuildError("This builder has only been reviewed for dracut 103")\n    if command(["/usr/sbin/getenforce"], env) != "Disabled":\n        raise BuildError("This initial payload version requires SELinux Disabled")\n    fips = Path("/proc/sys/crypto/fips_enabled")\n    if fips.exists() and fips.read_text().strip() != "0":\n        raise BuildError("FIPS operating mode has not been reviewed for this payload")\n    stage = work / "builder"\n    stage.mkdir(mode=0o700)\n    (stage / "conf").mkdir(mode=0o700)\n    (stage / "tmp").mkdir(mode=0o700)\n    vendor = Path("/usr/lib/dracut/dracut.conf.d")\n    vendor_names = sorted(p.name for p in vendor.glob("*.conf"))\n    for name in vendor_names:\n        if not SAFE_NAME.fullmatch(name):\n            raise BuildError("Unsupported vendor configuration filename")\n        (stage / "conf" / name).write_bytes(b"")\n    provider_paths = openssl_provider_paths()\n    provider_sources = sorted(set(provider_paths.values()))\n    if not any(Path(p).name == "legacy.so" for p in provider_paths):\n        raise BuildError("OpenSSL legacy provider not found in reviewed library paths")\n    source_hashes = {}\n    for source in (*SOURCE_FILES, *provider_sources):\n        path = Path(source)\n        info = path.stat()\n        if info.st_uid != 0 or info.st_mode & 0o022 or not stat.S_ISREG(info.st_mode):\n            raise BuildError("Untrusted source permissions: " + source)\n        source_hashes[source] = digest(path.read_bytes())\n    packages = command(["/usr/bin/rpm", "-q", "dracut", "systemd", "cryptsetup", "openssl-libs", "device-mapper"], env).splitlines()\n    raw = stage / "raw.cpio"\n    argv = dracut_argv(stage, raw, args.kernel, sorted(provider_paths))\n    # No inherited initdir/dracut variables: the outer image may contain secrets.\n    run_dracut(argv, clean_env(stage / "tmp"), supervised=args.supervised)\n    if vendor_names != sorted(p.name for p in vendor.glob("*.conf")):\n        raise BuildError("Vendor configuration set changed during construction")\n    if openssl_provider_paths() != provider_paths:\n        raise BuildError("OpenSSL provider paths changed during construction")\n    for source, expected in source_hashes.items():\n        if digest(Path(source).read_bytes()) != expected:\n            raise BuildError("Source changed during construction")\n    if raw.stat().st_size > MAX_BYTES:\n        raise BuildError("Payload exceeds size limit")\n    generated = parse_newc(raw.read_bytes(), allow_generated_setuid=True)\n    normalized_permissions = [\n        {"path": name, "from": "4755", "to": "0755", "content_sha256": digest(entry.data)}\n        for name, entry in sorted(generated.items()) if entry.mode & stat.S_ISUID\n    ]\n    entries = normalize_generated(generated)\n    validate_payload(entries)\n    copied_hashes = verify_installed_bytes(entries, source_hashes, provider_paths.items())\n    metadata = {"schema": 1, "purpose": "standard-dracut-shutdown-tools-only",\n                "kernel": args.kernel, "dracut": version, "packages": packages,\n                "modules": sorted(MODULES), "source_sha256": source_hashes,\n                "copied_elf_sha256": copied_hashes,\n                "normalized_permissions": normalized_permissions,\n                "standard_systemd_conf_sha256": digest(entries[SYSTEMD_CONFIG].data) if SYSTEMD_CONFIG in entries else None,\n                "providers": provider_sources, "selinux": "Disabled",\n                "proof_limit": "Build and static verification only; no shutdown or memory-wipe proof"}\n    entries["etc/v56-exitrd"] = Entry("etc/v56-exitrd", stat.S_IFDIR | 0o700)\n    entries[METADATA] = Entry(METADATA, stat.S_IFREG | 0o600, (json.dumps(metadata, sort_keys=True, indent=2) + "\\n").encode())\n    checksums = "".join(f"{digest(e.data)}  {e.name}\\n" for e in sorted(entries.values(), key=lambda e: e.name) if stat.S_ISREG(e.mode))\n    entries[CHECKSUMS] = Entry(CHECKSUMS, stat.S_IFREG | 0o600, checksums.encode())\n    archive = pack_newc(entries)\n    validate_payload(parse_newc(archive))\n    metadata["archive_sha256"] = digest(archive)\n    metadata["archive_bytes"] = len(archive)\n    metadata["regular_files"] = sum(stat.S_ISREG(e.mode) for e in entries.values())\n    metadata["checksums_path"] = CHECKSUMS\n    metadata["symlinks"] = {n: e.data.decode("ascii") for n, e in entries.items() if stat.S_ISLNK(e.mode)}\n    # Publication is exclusive. The caller only accepts the pair after exit 0.\n    with output.open("xb") as stream:\n        stream.write(archive)\n    with manifest.open("x", encoding="utf-8") as stream:\n        json.dump(metadata, stream, sort_keys=True, indent=2)\n        stream.write("\\n")\n    print("PAYLOAD_STRUMENTI_VERIFICATO " + metadata["archive_sha256"])\n\n\ndef main():\n    parser = argparse.ArgumentParser(description=__doc__)\n    sub = parser.add_subparsers(dest="action", required=True)\n    build_parser = sub.add_parser("build")\n    for option in ("work", "output", "manifest", "kernel"):\n        build_parser.add_argument("--" + option, required=True)\n    build_parser.add_argument("--supervised", action="store_true",\n                              help="keep nested dracut in the controlled trial process group")\n    args = parser.parse_args()\n    try:\n        build(args)\n    except (BuildError, OSError, ValueError, UnicodeError, subprocess.SubprocessError) as exc:\n        print("PAYLOAD_NON_CREATO: " + str(exc), file=sys.stderr)\n        return 1\n    return 0\n\n\nif __name__ == "__main__":\n    raise SystemExit(main())\n', 'candidate-verify.py': '#!/usr/bin/python3\n"""Read-only verification of the exitrd inside one datashur-maint candidate.\n\nRun with /usr/bin/python3 -I. Never unpack the outer initramfs: it contains the\ndetached LUKS header. Each lsinitrd invocation selects exactly ONE public member\nand streams it to memory (dracut 103 otherwise caches the entire decompressed\nimage). lsinitrd\'s temporary directory remains in the existing noswap tmpfs.\nNo shutdown program, copied executable, volume operation or image build runs.\n"""\n\nimport argparse\nfrom bisect import bisect_left\nimport bz2\nfrom contextlib import contextmanager\nimport ctypes\nimport hashlib\nimport io\nimport json\nimport lzma\nimport os\nfrom pathlib import Path\nimport re\nimport resource\nimport selectors\nimport signal\nimport stat\nimport subprocess\nimport sys\nimport time\nimport types\nimport zlib\n\n\nRAM = Path(\'/run/datashur-maint\')\nMAINTENANCE_LOCK = Path(\'/run/datashur-maint.lock\')\nBUILDER = Path(\'/usr/local/lib/v56-exitrd/payload-builder.py\')\nMODULE = Path(\'/usr/lib/dracut/modules.d/98v56-exitrd\')\nLSINITRD = Path(\'/usr/bin/lsinitrd\')\nPAYLOAD = \'usr/lib/v56-exitrd/payload.cpio\'\nMANIFEST = \'usr/lib/v56-exitrd/metadata.json\'\nPAYLOAD_SUM = \'usr/lib/v56-exitrd/payload.sha256\'\n# dracut-ng/103/dracut-init.sh inst_hook writes /var/lib, not /usr/lib.\nHOOK = \'var/lib/dracut/hooks/pre-pivot/98-stage-exitrd.sh\'\nMODULE_LIST = \'usr/lib/dracut/modules.txt\'\nMAX_IMAGE = 1024 * 1024 * 1024\nMAX_OUTER_BYTES = 2 * MAX_IMAGE\nBLOCK = 65536\nMAX_MEMBER = 128 * 1024 * 1024\nMEMBERS = {PAYLOAD: MAX_MEMBER, MANIFEST: 2 * 1024 * 1024,\n           PAYLOAD_SUM: 256, HOOK: 128 * 1024, MODULE_LIST: 64 * 1024}\nEXTERNAL_FIELDS = {\'archive_sha256\', \'archive_bytes\', \'regular_files\',\n                   \'checksums_path\', \'symlinks\'}\nINTERNAL_FIELDS = {\'schema\', \'purpose\', \'kernel\', \'dracut\', \'packages\', \'modules\',\n                   \'source_sha256\', \'copied_elf_sha256\', \'normalized_permissions\',\n                   \'standard_systemd_conf_sha256\', \'providers\', \'selinux\', \'proof_limit\'}\nHEX = re.compile(r\'[0-9a-f]{64}\\Z\')\n\n\nclass VerifyError(Exception):\n    """Only fixed diagnostics are exposed; never include candidate contents."""\n\n\ndef sha256(data):\n    return hashlib.sha256(data).hexdigest()\n\n\ndef identity(info):\n    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,\n            info.st_ctime_ns, info.st_mode, info.st_uid, info.st_gid, info.st_nlink)\n\n\ndef trusted_file(path, limit=MAX_MEMBER, *, no_symlink=False):\n    """Read root-controlled system bytes, checking both link and target ancestry."""\n    path = Path(path)\n    if not path.is_absolute() or \'..\' in path.parts:\n        raise VerifyError(\'Invalid installed source path\')\n    resolved = path.resolve(strict=True)\n    target = resolved.lstat()\n    for candidate in set((path, resolved, *path.parents, *resolved.parents)):\n        info = target if candidate == resolved else candidate.lstat()\n        if info.st_uid != 0:\n            raise VerifyError(\'Installed source is not controlled by root\')\n        if stat.S_ISLNK(info.st_mode):\n            if no_symlink or candidate == resolved:\n                raise VerifyError(\'Symlink in protected installation path\')\n        elif info.st_mode & 0o022:\n            raise VerifyError(\'Installed source is writable by others\')\n        if candidate not in (path, resolved) and not (stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)):\n            raise VerifyError(\'Invalid installed source ancestry\')\n        if candidate == resolved and not stat.S_ISREG(info.st_mode):\n            raise VerifyError(\'Invalid installed source type or size\')\n    fd = os.open(resolved, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)\n    with os.fdopen(fd, \'rb\') as stream:\n        before = os.fstat(stream.fileno())\n        if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= limit:\n            raise VerifyError(\'Invalid installed source type or size\')\n        # Match the checked inode, including its owner and permissions, before reading.\n        if identity(before) != identity(target):\n            raise VerifyError(\'Installed source changed before reading\')\n        data = stream.read(limit + 1)\n        if len(data) > limit or identity(before) != identity(os.fstat(stream.fileno())):\n            raise VerifyError(\'Installed source changed while reading\')\n    if identity(before) != identity(resolved.stat()) or path.resolve(strict=True) != resolved:\n        raise VerifyError(\'Installed source was replaced while reading\')\n    return data\n\n\ndef mount_at(path, mountinfo):\n    found = None\n    seen = set()\n    for line in mountinfo.splitlines():\n        left, right = line.split(\' - \', 1)\n        left, right = left.split(), right.split()\n        point = Path(re.sub(r\'\\\\([0-7]{3})\', lambda m: chr(int(m[1], 8)), left[4]))\n        if point == path or point in path.parents:\n            if point in seen:\n                raise VerifyError(\'Stacked mounts on candidate path ancestry\')\n            seen.add(point)\n            if found is None or len(str(point)) > len(str(found[0])):\n                found = point, right[0], set(left[5].split(\',\')), set(right[2].split(\',\'))\n    return found\n\n\ndef guard_candidate(image, kernel, mountinfo=None):\n    if os.geteuid() != 0:\n        raise VerifyError(\'Candidate verification requires root\')\n    if not re.fullmatch(r\'[A-Za-z0-9_.+-]+\', kernel):\n        raise VerifyError(\'Invalid kernel version\')\n    if image != RAM / (\'prova-\' + kernel + \'.img\') or not image.is_absolute():\n        raise VerifyError(\'Only the named datashur-maint RAM candidate is accepted\')\n    for directory in (RAM / \'tmp\', RAM, *RAM.parents):\n        info = directory.lstat()\n        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:\n            raise VerifyError(\'Untrusted RAM directory ancestry\')\n        if directory in (RAM, RAM / \'tmp\') and stat.S_IMODE(info.st_mode) != 0o700:\n            raise VerifyError(\'Maintenance RAM directories must have mode 0700\')\n    rows = Path(\'/proc/self/mountinfo\').read_text() if mountinfo is None else mountinfo\n    for directory in (RAM, RAM / \'tmp\', image):\n        mount = mount_at(directory, rows)\n        if (not mount or mount[0] != RAM or mount[1] != \'tmpfs\' or \'rw\' not in mount[2]\n                or not {\'rw\', \'noswap\'} <= mount[3]):\n            raise VerifyError(\'Candidate and temporary directory must share dedicated noswap tmpfs\')\n    info = image.lstat()\n    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077\n            or info.st_nlink != 1 or not 0 < info.st_size <= MAX_IMAGE):\n        raise VerifyError(\'Candidate must be one private root-owned regular file\')\n    return info\n\n\ndef hash_fd(fd):\n    value, offset = hashlib.sha256(), 0\n    while True:\n        block = os.pread(fd, 1024 * 1024, offset)\n        if not block:\n            return value.hexdigest()\n        offset += len(block)\n        if offset > MAX_IMAGE:\n            raise VerifyError(\'Candidate grew beyond its size limit\')\n        value.update(block)\n\n\n@contextmanager\ndef deferred_spawn_signals():\n    """Queue handled signals until an explicit dispatch or completed cleanup.\n\n    These CLI programs spawn on the main thread. Temporary Python handlers do\n    not block signals in the child: exec resets caught handlers to defaults.\n    Ignored/default dispositions are left unchanged, and no preexec_fn is used.\n    """\n    saved, pending = {}, []\n    def defer(signum, frame):\n        pending.append((signum, frame))\n    def dispatch_pending():\n        while pending:\n            signum, frame = pending.pop(0)\n            saved[signum](signum, frame)\n    try:\n        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):\n            handler = signal.getsignal(signum)\n            if callable(handler):\n                saved[signum] = handler\n                signal.signal(signum, defer)\n        yield dispatch_pending\n    finally:\n        # Child acquisition or cleanup has finished. Block while restoring all\n        # handlers so an arriving signal cannot interrupt restoration. This\n        # mask is never active during Popen and is not inherited by its child.\n        previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, saved)\n        try:\n            for signum, handler in saved.items():\n                signal.signal(signum, handler)\n        finally:\n            signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)\n        for signum, frame in pending:\n            saved[signum](signum, frame)\n\n\ndef bounded_command(argv, limit, *, pass_fds=(), timeout=180, supervised=False, raw_crc=False):\n    """Bound stdout while reading; do not capture or expose command stderr."""\n    env = {\'PATH\': \'/usr/sbin:/usr/bin:/sbin:/bin\', \'LC_ALL\': \'C\',\n           \'LANG\': \'C\', \'HOME\': \'/\', \'TMPDIR\': str(RAM / \'tmp\')}\n    if raw_crc:\n        # dracut 103 dispatches raw 070702 to xzcat. The caller has already\n        # validated the archive; xzcat can pass its uncompressed bytes to cpio.\n        env[\'XZ_DEFAULTS\'] = \'--force\'\n    process, selector = None, None\n    try:\n        # Keep one deferral scope from before spawn through the final reap.\n        # Repeated handled signals cannot interrupt cleanup or release the PID\n        # before the group\'s last signal, even at the spawn handoff.\n        with deferred_spawn_signals() as check_signals:\n            try:\n                process = subprocess.Popen(argv, cwd=\'/\', env=env, stdin=subprocess.DEVNULL,\n                                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,\n                                           pass_fds=pass_fds, start_new_session=not supervised)\n                # Setup failures must also terminate and reap the child.\n                selector = selectors.DefaultSelector()\n                selector.register(process.stdout, selectors.EVENT_READ)\n                output = bytearray()\n                deadline = time.monotonic() + timeout\n                while True:\n                    check_signals()\n                    if not selector.get_map():\n                        exited = os.waitid(os.P_PID, process.pid,\n                                           os.WEXITED | os.WNOWAIT | os.WNOHANG)\n                        if exited is not None:\n                            if exited.si_code != os.CLD_EXITED or exited.si_status != 0:\n                                raise VerifyError(\'Selected member could not be read\')\n                            break\n                    remaining = deadline - time.monotonic()\n                    if remaining <= 0:\n                        raise VerifyError(\'Member read timed out\')\n                    interval = min(remaining, .05)\n                    if not selector.get_map():\n                        time.sleep(interval)\n                        continue\n                    for key, _ in selector.select(interval):\n                        block = os.read(key.fd, min(65536, limit + 1 - len(output)))\n                        if not block:\n                            selector.unregister(key.fileobj)\n                        else:\n                            output.extend(block)\n                            if len(output) > limit:\n                                raise VerifyError(\'Selected member exceeds its size limit\')\n                # Establish completion while the leader PID is still retained;\n                # cancellation queued by the last observation still cleans up.\n                check_signals()\n            except BaseException:\n                if process is not None:\n                    try:\n                        if supervised:\n                            # The controller owns the shared group and keeps\n                            # its leader reserved until its final group signal.\n                            os.kill(process.pid, signal.SIGKILL)\n                        else:\n                            os.killpg(process.pid, signal.SIGKILL)\n                    except ProcessLookupError:\n                        pass\n                    try:\n                        process.wait(timeout=5)\n                    except subprocess.TimeoutExpired:\n                        pass\n                raise\n            # Success needs no group signal. Reap outside the cleanup handler\n            # so no later exception can signal a released process-group number.\n            process.wait(timeout=5)\n            return bytes(output)\n    finally:\n        try:\n            if selector is not None:\n                selector.close()\n        finally:\n            if process is not None:\n                process.stdout.close()\n\n\ndef extract_member(fd, name, *, supervised=False, maintenance_lock_fd=None, raw_crc=False):\n    if name not in MEMBERS:\n        raise VerifyError(\'Member is outside the public exitrd allowlist\')\n    # lsinitrd and the commands it execs may outlive their controller. Keep\n    # the shared lock description alongside the read-only candidate descriptor.\n    inherited = (fd,) if maintenance_lock_fd is None else (fd, maintenance_lock_fd)\n    return bounded_command([str(LSINITRD), \'-f\', name, \'/proc/self/fd/\' + str(fd)],\n                           MEMBERS[name], pass_fds=inherited, supervised=supervised, raw_crc=raw_crc)\n\n\ndef zstd_frame(source):\n    """Decode precisely one frame and leave the source at the next boundary.\n\n    Fedora\'s Python 3.13 lacks compression.zstd. Use libzstd\'s stable streaming\n    interface; a CLI concatenating frames would hide their kernel boundaries.\n    """\n    class Buffer(ctypes.Structure):\n        _fields_ = [(\'data\', ctypes.c_void_p), (\'size\', ctypes.c_size_t), (\'pos\', ctypes.c_size_t)]\n    lib = ctypes.CDLL(\'libzstd.so.1\')\n    ptr = ctypes.c_void_p\n    size = ctypes.c_size_t\n    for name, result, args in (\n            (\'ZSTD_createDCtx\', ptr, []), (\'ZSTD_freeDCtx\', size, [ptr]),\n            (\'ZSTD_DCtx_setParameter\', size, [ptr, ctypes.c_int, ctypes.c_int]),\n            (\'ZSTD_decompressStream\', size, [ptr, ctypes.POINTER(Buffer), ctypes.POINTER(Buffer)]),\n            (\'ZSTD_isError\', ctypes.c_uint, [size])):\n        fn = getattr(lib, name)\n        fn.restype, fn.argtypes = result, args\n    ctx = lib.ZSTD_createDCtx()\n    if not ctx:\n        raise VerifyError(\'Cannot initialize outer archive decoder\')\n    try:\n        # ZSTD_d_windowLogMax (public zstd.h enum): cap decoder RAM at 128 MiB.\n        if lib.ZSTD_isError(lib.ZSTD_DCtx_setParameter(ctx, 100, 27)):\n            raise VerifyError(\'Cannot limit outer archive decoder\')\n        output = ctypes.create_string_buffer(BLOCK)\n        while chunk := compressed_input(source):\n            incoming = Buffer(ctypes.cast(ctypes.c_char_p(chunk), ptr), len(chunk), 0)\n            while True:\n                outgoing = Buffer(ctypes.addressof(output), BLOCK, 0)\n                result = lib.ZSTD_decompressStream(ctx, ctypes.byref(outgoing), ctypes.byref(incoming))\n                if lib.ZSTD_isError(result):\n                    raise VerifyError(\'Invalid compressed outer archive\')\n                if outgoing.pos:\n                    yield output.raw[:outgoing.pos]\n                if result == 0:\n                    source.seek(incoming.pos - len(chunk), os.SEEK_CUR)\n                    return\n                if incoming.pos == incoming.size and outgoing.pos < BLOCK:\n                    break\n        raise VerifyError(\'Truncated compressed outer archive\')\n    finally:\n        lib.ZSTD_freeDCtx(ctx)\n\n\nLZ4_LEGACY_MAGIC = b\'\\x02\\x21\\x4c\\x18\'\n\n\ndef lz4_legacy_frame(source):\n    """Decode dracut\'s lz4 -l stream using the kernel\'s 8 MiB block limit."""\n    lib = ctypes.CDLL(\'liblz4.so.1\')\n    lib.LZ4_compressBound.argtypes = [ctypes.c_int]\n    lib.LZ4_compressBound.restype = ctypes.c_int\n    lib.LZ4_decompress_safe.argtypes = [ctypes.c_char_p, ctypes.c_void_p, ctypes.c_int, ctypes.c_int]\n    lib.LZ4_decompress_safe.restype = ctypes.c_int\n    block_size = 8 * 1024**2\n    max_input = lib.LZ4_compressBound(block_size)\n    output = ctypes.create_string_buffer(block_size)\n    compressed_input(source, 4)  # Magic already checked by the dispatcher.\n    while True:\n        word = compressed_input(source, 4)\n        if not any(word):\n            # At EOF Heads pads to a 512-byte boundary before appending newc.\n            # unlz4 needs four zeros there to stop before the appended header.\n            if len(word) < 4 and len(word) + (-source.tell() % 512) < 4:\n                raise VerifyError(\'Insufficient LZ4 padding for the Heads overlay\')\n            # unlz4 leaves zero padding for the outer initramfs reader.\n            source.seek(-len(word), os.SEEK_CUR)\n            return\n        if word == LZ4_LEGACY_MAGIC:\n            continue  # The kernel also joins consecutive legacy streams.\n        size = int.from_bytes(word, \'little\')\n        if len(word) != 4 or size > max_input:\n            raise VerifyError(\'Invalid compressed outer archive\')\n        chunk = compressed_input(source, size)\n        if len(chunk) != size:\n            raise VerifyError(\'Truncated compressed outer archive\')\n        length = lib.LZ4_decompress_safe(chunk, output, size, block_size)\n        if length <= 0:\n            raise VerifyError(\'Invalid compressed outer archive\')\n        for offset in range(0, length, BLOCK):\n            yield output[offset:min(offset + BLOCK, length)]\n\n\ndef compressed_input(source, size=BLOCK):\n    chunk = source.read(size)\n    if source.tell() > MAX_IMAGE:\n        raise VerifyError(\'Candidate grew beyond its size limit\')\n    return chunk\n\n\ndef decompressed_frame(source, magic):\n    """Bound each decode and preserve unconsumed input, even after a trailer."""\n    if magic.startswith(b\'\\x28\\xb5\\x2f\\xfd\'):\n        yield from zstd_frame(source)\n        return\n    if magic.startswith(LZ4_LEGACY_MAGIC):\n        yield from lz4_legacy_frame(source)\n        return\n    gzip = magic.startswith(b\'\\x1f\\x8b\')\n    if gzip:\n        decoder = zlib.decompressobj(31)\n    elif magic.startswith(b\'BZh\'):\n        decoder = bz2.BZ2Decompressor()\n    elif magic.startswith((b\'\\xfd7zXZ\\x00\', b\'\\x5d\\x00\')):\n        decoder = lzma.LZMADecompressor(memlimit=128 * 1024**2)\n    else:\n        raise VerifyError(\'Unsupported outer archive compression\')\n    chunk = b\'\'\n    while not decoder.eof:\n        if (gzip and not chunk) or (not gzip and decoder.needs_input):\n            chunk = compressed_input(source)\n            if not chunk:\n                raise VerifyError(\'Truncated compressed outer archive\')\n        data = decoder.decompress(chunk, BLOCK)\n        if data:\n            yield data\n        chunk = decoder.unconsumed_tail if gzip else b\'\'\n    source.seek(-len(decoder.unused_data), os.SEEK_CUR)\n\n\nclass FrameReader(io.RawIOBase):\n    """Adapt bounded decompressor chunks to a buffered file, never caching a frame."""\n    def __init__(self, chunks):\n        self.chunks = chunks\n        self.pending = b\'\'\n\n    def readable(self):\n        return True\n\n    def readinto(self, dest):\n        if not self.pending:\n            self.pending = next(self.chunks, b\'\')\n        count = min(len(dest), len(self.pending))\n        dest[:count] = self.pending[:count]\n        self.pending = self.pending[count:]\n        return count\n\n    def close(self):\n        self.chunks.close()\n        super().close()\n\n\ndef scan_outer_inventory(fd, public_members=MEMBERS):\n    """Hash selected public files at unique regular entries across all archives.\n\n    Never unpack any file. Other bodies, including the detached header, are only\n    advanced in bounded chunks. A symlink elsewhere in the image is ordinary;\n    a member *under* such a path makes its effective destination ambiguous.\n    """\n    public = {os.fsencode(n): n for n in public_members}\n    required = public.keys() | {b\'etc/crypttab\', b\'luks/header.img\'}\n    digests = {}\n    raw_crc = False\n    seen = set()\n    directories = {b\'\'}\n    names, nondirs = set(), set()\n    total = entries = name_bytes = 0\n    image_size = os.fstat(fd).st_size\n    if not 0 < image_size <= MAX_IMAGE:\n        raise VerifyError(\'Invalid outer archive size\')\n\n    def account(count):\n        nonlocal total\n        total += count\n        if total > MAX_OUTER_BYTES:\n            raise VerifyError(\'Expanded outer archive exceeds its size limit\')\n\n    def read(stream, n):\n        account(n)\n        data = stream.read(n)\n        if len(data) != n:\n            raise VerifyError(\'Truncated outer archive\')\n        return data\n\n    def skip_padding(stream):\n        skipped = 0\n        while data := stream.peek(1):\n            padding = len(data) - len(data.lstrip(b\'\\0\'))\n            if padding:\n                read(stream, padding)\n                skipped += padding\n            if padding < len(data):\n                return True, skipped\n        return False, skipped\n\n    def archive(stream):\n        nonlocal entries, name_bytes\n        while True:\n            header = read(stream, 110)\n            if header[:6] not in (b\'070701\', b\'070702\') or not re.fullmatch(b\'[0-9a-fA-F]{104}\', header[6:]):\n                raise VerifyError(\'Malformed outer newc header\')\n            fields = [int(header[i:i+8], 16) for i in range(6, 110, 8)]\n            mode, links, length, namesize, crc = fields[1], fields[4], fields[6], fields[11], fields[12]\n            entries += 1\n            name_bytes += namesize\n            if not 1 <= namesize <= 4096 or entries > 200000 or name_bytes > 32 * 1024**2:\n                raise VerifyError(\'Outer archive inventory exceeds its limits\')\n            raw = read(stream, namesize)\n            read(stream, -(110 + namesize) % 4)\n            name = raw.rstrip(b\'\\0\')\n            if raw == name or not name or b\'\\0\' in name or name.startswith(b\'/\') or b\'..\' in name.split(b\'/\'):\n                raise VerifyError(\'Unsupported outer archive pathname\')\n            if name == b\'TRAILER!!!\':\n                if length:\n                    raise VerifyError(\'Invalid outer archive trailer\')\n                return\n            kind = stat.S_IFMT(mode)\n            if kind != stat.S_IFDIR and name.split(b\'/\')[-1] in (b\'\', b\'.\'):\n                raise VerifyError(\'Malformed outer archive pathname\')\n            # mkdir("parent/.") cannot create a missing parent. A trailing\n            # slash on its own is valid for a directory, including "./".\n            ends_in_dot = name.rstrip(b\'/\').rsplit(b\'/\', 1)[-1] == b\'.\'\n            name = os.path.normpath(name)\n            names.add(name)\n            if kind == stat.S_IFDIR:\n                if not ends_in_dot and os.path.dirname(name) in directories and not length:\n                    directories.add(name)\n            else:\n                nondirs.add(name)\n            if name in required:\n                if name in seen or kind != stat.S_IFREG or links != 1:\n                    raise VerifyError(\'Duplicate or nonregular protected outer member\')\n                # The kernel creates entries in order; an explicitly named\n                # file can be present in cpio\'s listing before its directory.\n                if os.path.dirname(name) not in directories:\n                    raise VerifyError(\'Missing or non-directory protected outer parent\')\n                seen.add(name)\n            member = public.get(name)\n            if member is not None and length > MEMBERS[member]:\n                raise VerifyError(\'Selected member exceeds its size limit\')\n            digest = hashlib.sha256() if member is not None else None\n            remaining = length\n            checksum = 0\n            if stream is source and digest is None and header[:6] == b\'070701\':\n                # The ordinary raw detached header can be skipped entirely.\n                # A compressed member still needs to pass through the decoder.\n                account(remaining)\n                if stream.seek(remaining, os.SEEK_CUR) > image_size:\n                    raise VerifyError(\'Truncated outer archive\')\n                remaining = 0\n            while remaining:\n                block = read(stream, min(remaining, BLOCK))\n                if digest is not None:\n                    digest.update(block)\n                if header[:6] == b\'070702\':\n                    checksum += sum(block)\n                remaining -= len(block)\n            # GNU cpio stores zero on symlinks even when the target is nonempty.\n            if checksum % (1 << 32) != crc and not (kind == stat.S_IFLNK and crc == 0):\n                raise VerifyError(\'Invalid outer archive checksum or selected bytes\')\n            if digest is not None:\n                digests[member] = digest.digest()\n            read(stream, -length % 4)\n\n    with os.fdopen(os.dup(fd), \'rb\', buffering=BLOCK) as source:\n        source.seek(0)\n        while skip_padding(source)[0]:\n            # peek(n) may return fewer than n bytes at a buffer boundary.\n            offset = source.tell()\n            magic = source.read(6)\n            source.seek(offset)\n            if magic in (b\'070701\', b\'070702\'):\n                if offset % 4:\n                    raise VerifyError(\'Misaligned outer newc archive\')\n                if magic == b\'070702\':\n                    raw_crc = True\n                archive(source)\n            else:\n                with io.BufferedReader(FrameReader(decompressed_frame(source, magic)), BLOCK) as frame:\n                    present, skipped = skip_padding(frame)\n                    if not present:\n                        raise VerifyError(\'Empty compressed outer archive\')\n                    while present:\n                        if skipped % 4:\n                            raise VerifyError(\'Misaligned compressed outer newc archive\')\n                        archive(frame)\n                        present, skipped = skip_padding(frame)\n    if seen != required:\n        raise VerifyError(\'Missing protected outer archive member\')\n    ordered = sorted(names)\n    for name in nondirs:\n        child = bisect_left(ordered, name + b\'/\')\n        if child < len(ordered) and ordered[child].startswith(name + b\'/\'):\n            raise VerifyError(\'Non-directory ancestor in outer archive\')\n    return digests, raw_crc\n\n\ndef check_public_bytes(digests, public):\n    if digests != {n: hashlib.sha256(data).digest() for n, data in public.items()}:\n        raise VerifyError(\'Invalid outer archive checksum or selected bytes\')\n\n\ndef strict_json(data):\n    def unique(pairs):\n        result = {}\n        for key, value in pairs:\n            if key in result:\n                raise VerifyError(\'Duplicate metadata field\')\n            result[key] = value\n        return result\n    result = json.loads(data.decode(\'utf-8\'), object_pairs_hook=unique,\n                        parse_constant=lambda _: (_ for _ in ()).throw(VerifyError(\'Invalid metadata number\')))\n    if not isinstance(result, dict):\n        raise VerifyError(\'Metadata must be an object\')\n    return result\n\n\ndef verify_payload(builder, payload, manifest_bytes, sum_bytes, kernel, source_reader=trusted_file):\n    """Validate public bytes in memory, then compare them with installed sources."""\n    digest = sha256(payload)\n    if sum_bytes != (digest + \'  payload.cpio\\n\').encode(\'ascii\'):\n        raise VerifyError(\'Outer payload checksum does not match\')\n    metadata = strict_json(manifest_bytes)\n    if set(metadata) != INTERNAL_FIELDS | EXTERNAL_FIELDS:\n        raise VerifyError(\'Unexpected metadata schema fields\')\n    if (type(metadata[\'schema\']) is not int or metadata[\'schema\'] != 1\n            or metadata[\'purpose\'] != \'standard-dracut-shutdown-tools-only\'\n            or metadata[\'kernel\'] != kernel or metadata[\'selinux\'] != \'Disabled\'\n            or metadata[\'modules\'] != sorted(builder.MODULES)\n            or not isinstance(metadata[\'dracut\'], str)\n            or not re.fullmatch(r\'dracut 103(?:[-.][A-Za-z0-9_.+-]+)?\', metadata[\'dracut\'])\n            or metadata[\'archive_sha256\'] != digest\n            or type(metadata[\'archive_bytes\']) is not int or metadata[\'archive_bytes\'] != len(payload)\n            or metadata[\'checksums_path\'] != builder.CHECKSUMS):\n        raise VerifyError(\'Payload metadata does not match the candidate\')\n    if not isinstance(metadata[\'packages\'], list) or not metadata[\'packages\'] or any(not isinstance(p, str) or not p for p in metadata[\'packages\']):\n        raise VerifyError(\'Invalid package metadata\')\n    entries = builder.parse_newc(payload)\n    builder.validate_payload(entries)\n    for name in (builder.METADATA, builder.CHECKSUMS):\n        if name not in entries or not stat.S_ISREG(entries[name].mode):\n            raise VerifyError(\'Payload integrity metadata must be regular files\')\n    inner = strict_json(entries[builder.METADATA].data)\n    expected_inner = {key: metadata[key] for key in INTERNAL_FIELDS}\n    # Python container equality conflates JSON true, 1 and 1.0.\n    if json.dumps(inner, sort_keys=True) != json.dumps(expected_inner, sort_keys=True):\n        raise VerifyError(\'Internal and external metadata disagree\')\n    expected_checksums = \'\'.join(sha256(entry.data) + \'  \' + entry.name + \'\\n\'\n                                 for entry in sorted(entries.values(), key=lambda e: e.name)\n                                 if stat.S_ISREG(entry.mode) and entry.name != builder.CHECKSUMS).encode(\'ascii\')\n    if entries[builder.CHECKSUMS].data != expected_checksums:\n        raise VerifyError(\'Payload checksums are incomplete or do not match\')\n    if (type(metadata[\'regular_files\']) is not int\n            or metadata[\'regular_files\'] != sum(stat.S_ISREG(e.mode) for e in entries.values())\n            or metadata[\'symlinks\'] != {n: e.data.decode(\'ascii\') for n, e in entries.items() if stat.S_ISLNK(e.mode)}):\n        raise VerifyError(\'Payload inventory does not match metadata\')\n    config = entries.get(builder.SYSTEMD_CONFIG)\n    if metadata[\'standard_systemd_conf_sha256\'] != (sha256(config.data) if config else None):\n        raise VerifyError(\'Systemd configuration checksum does not match\')\n    for name in builder.REQUIRED:\n        if name != \'shutdown\' and not entries[builder.resolve_entry(entries, name)].data.startswith(b\'\\x7fELF\'):\n            raise VerifyError(\'A required tool is not an ELF executable\')\n    normalized = metadata[\'normalized_permissions\']\n    if not isinstance(normalized, list):\n        raise VerifyError(\'Invalid permission normalization metadata\')\n    seen = set()\n    for item in normalized:\n        if (not isinstance(item, dict) or set(item) != {\'path\', \'from\', \'to\', \'content_sha256\'}\n                or not isinstance(item[\'path\'], str) or item[\'path\'] in seen\n                or item[\'path\'] not in builder.GENERATED_SETUID_MOUNTS\n                or item[\'from\'] != \'4755\' or item[\'to\'] != \'0755\'\n                or item[\'content_sha256\'] != sha256(entries[item[\'path\']].data)\n                or stat.S_IMODE(entries[item[\'path\']].mode) != 0o755):\n            raise VerifyError(\'Permission normalization metadata does not match\')\n        seen.add(item[\'path\'])\n    provider_paths = builder.openssl_provider_paths()\n    provider_sources = sorted(set(provider_paths.values()))\n    if metadata[\'providers\'] != provider_sources or not any(Path(p).name == \'legacy.so\' for p in provider_paths):\n        raise VerifyError(\'Installed OpenSSL providers differ from the build\')\n    expected_sources = set(builder.SOURCE_FILES) | set(provider_sources)\n    hashes = metadata[\'source_sha256\']\n    if not isinstance(hashes, dict) or set(hashes) != expected_sources:\n        raise VerifyError(\'Installed source inventory differs from the build\')\n    for source, expected in hashes.items():\n        if not isinstance(expected, str) or not HEX.fullmatch(expected) or sha256(source_reader(source)) != expected:\n            raise VerifyError(\'Installed source checksum differs from the build\')\n    for lookup, source in provider_paths.items():\n        if lookup != source and sha256(source_reader(lookup)) != hashes[source]:\n            raise VerifyError(\'OpenSSL provider lookup differs from its verified source\')\n    # Match the stock scripts, every copied ELF, their interpreters and all\n    # selected providers using the same checks as the builder.\n    copied = builder.verify_installed_bytes(entries, hashes, provider_paths.items())\n    if not isinstance(metadata[\'copied_elf_sha256\'], dict) or copied != metadata[\'copied_elf_sha256\']:\n        raise VerifyError(\'Copied ELF inventory differs from installed sources\')\n    for source, expected in copied.items():\n        if sha256(source_reader(source)) != expected:\n            raise VerifyError(\'Installed ELF changed during verification\')\n    return digest, len(entries)\n\n\ndef load_builder(source):\n    module = types.ModuleType(\'_v56_installed_payload_builder\')\n    module.__file__ = str(BUILDER)\n    sys.modules[module.__name__] = module\n    exec(compile(source, str(BUILDER), \'exec\'), module.__dict__)\n    return module\n\n\ndef check_swap():\n    """lsinitrd and the verifier also hold candidate bytes in process memory."""\n    try:\n        rows = Path(\'/proc/swaps\').read_bytes().splitlines()\n        if not rows or rows[0].split() != [b\'Filename\', b\'Type\', b\'Size\', b\'Used\', b\'Priority\']:\n            raise VerifyError(\'Cannot identify active swap\')\n        for row in rows[1:]:\n            fields = row.split()\n            if len(fields) != 5 or fields[1] != b\'partition\':\n                raise VerifyError(\'Verification requires disabled swap or memory-only zram\')\n            info = Path(os.fsdecode(fields[0])).stat()\n            if not stat.S_ISBLK(info.st_mode):\n                raise VerifyError(\'Cannot identify active swap device\')\n            dev = info.st_rdev\n            sysdev = Path(f\'/sys/dev/block/{os.major(dev)}:{os.minor(dev)}\').resolve(strict=True)\n            if sysdev.parent != Path(\'/sys/devices/virtual/block\') or not re.fullmatch(r\'zram[0-9]+\', sysdev.name):\n                raise VerifyError(\'Disk-backed swap is active\')\n            try:\n                backing = (sysdev / \'backing_dev\').read_bytes().strip()\n            except FileNotFoundError:\n                continue  # The zram driver was built without writeback support.\n            if backing != b\'none\':\n                raise VerifyError(\'Active zram swap has a writeback device\')\n    except OSError as exc:\n        raise VerifyError(\'Cannot verify active swap configuration\') from exc\n\n\n@contextmanager\ndef checked_image(image, kernel):\n    check_swap()\n    initial = guard_candidate(image, kernel)\n    fd = os.open(image, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)\n    try:\n        if identity(initial) != identity(os.fstat(fd)):\n            raise VerifyError(\'Candidate was replaced before reading\')\n        if os.pread(fd, 2, 0) == b\'MZ\':\n            raise VerifyError(\'UEFI containers are not supported\')\n        before = hash_fd(fd)\n        yield fd, before\n        after = hash_fd(fd)\n        final = guard_candidate(image, kernel)\n        if before != after or identity(initial) != identity(final) or identity(initial) != identity(os.fstat(fd)):\n            raise VerifyError(\'Candidate changed during verification\')\n    finally:\n        os.close(fd)\n\n\ndef verify_candidate(image, kernel, *, supervised=False, maintenance_lock_fd=None, header_inventory=False):\n    with checked_image(image, kernel) as (fd, before):\n        if header_inventory:\n            # The maintenance CLI already holds its lock and separately checks\n            # header/crypttab contents and the module list with lsinitrd.\n            scan_outer_inventory(fd, (MODULE_LIST,))\n            return {\'status\': \'header-inventory-checked\', \'kernel\': kernel}\n        trusted = {path: trusted_file(path, no_symlink=True) for path in\n                   (BUILDER, MODULE / \'module-setup.sh\', MODULE / \'stage-exitrd.sh\', LSINITRD)}\n        builder = load_builder(trusted[BUILDER])\n        digests, raw_crc = scan_outer_inventory(fd)\n        public = {name: extract_member(fd, name, supervised=supervised,\n                                      maintenance_lock_fd=maintenance_lock_fd, raw_crc=raw_crc)\n                  for name in MEMBERS}\n        if public[HOOK] != trusted[MODULE / \'stage-exitrd.sh\']:\n            raise VerifyError(\'Embedded boot hook differs from the installed hook\')\n        modules = public[MODULE_LIST].decode(\'ascii\').splitlines()\n        if (not modules or len(modules) != len(set(modules))\n                or any(not re.fullmatch(r\'[A-Za-z0-9_.+-]+\', name) for name in modules)\n                or not {\'v56-exitrd\', \'datashur-maint\'} <= set(modules)):\n            raise VerifyError(\'Required outer dracut modules are absent or malformed\')\n        check_public_bytes(digests, public)\n        payload_hash, count = verify_payload(builder, public[PAYLOAD], public[MANIFEST], public[PAYLOAD_SUM], kernel)\n    for path, content in trusted.items():\n        if trusted_file(path, no_symlink=True) != content:\n            raise VerifyError(\'Verifier installation changed during verification\')\n    return {\'schema\': 1, \'status\': \'verified\', \'kernel\': kernel,\n            \'image_sha256\': before, \'payload_sha256\': payload_hash,\n            \'payload_entries\': count, \'verification\': \'static-only\'}\n\n\ndef main(argv=None):\n    parser = argparse.ArgumentParser(description=__doc__)\n    parser.add_argument(\'--image\', required=True)\n    parser.add_argument(\'--kernel\', required=True)\n    parser.add_argument(\'--header-inventory\', action=\'store_true\',\n                        help=\'check the outer inventory required by header-only maintenance\')\n    parser.add_argument(\'--supervised\', action=\'store_true\',\n                        help=\'controller owns this exclusive process group and its final cleanup\')\n    parser.add_argument(\'--maintenance-lock-fd\', type=int, help=argparse.SUPPRESS)\n    args = parser.parse_args(argv)\n    if args.supervised and (os.getpgrp() != os.getpid() or os.getsid(0) != os.getpid()):\n        parser.error(\'supervised verification requires its own session/process-group leader\')\n    verification = {\'supervised\': True} if args.supervised else {}\n    if args.header_inventory:\n        verification[\'header_inventory\'] = True\n    if args.maintenance_lock_fd is not None:\n        fd = args.maintenance_lock_fd\n        if not args.supervised or fd < 3:\n            parser.error(\'maintenance lock descriptor requires a supervised verifier and a non-stdio descriptor\')\n        try:\n            if not os.path.samestat(os.fstat(fd), MAINTENANCE_LOCK.lstat()):\n                parser.error(\'unexpected maintenance lock descriptor\')\n            # Inherit it only at the explicit member-reader launch below.\n            os.set_inheritable(fd, False)\n        except OSError:\n            parser.error(\'cannot identify inherited maintenance lock\')\n        verification[\'maintenance_lock_fd\'] = fd\n    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))\n    os.umask(0o077)\n    sys.dont_write_bytecode = True\n    # WNOWAIT requires waitable children; an inherited SIG_IGN auto-reaps them.\n    # Set this only at CLI startup, never when importing the verifier.\n    signal.signal(signal.SIGCHLD, signal.SIG_DFL)\n    def interrupted(signum, frame):\n        raise VerifyError(\'Candidate verification interrupted\')\n    old_handlers = {sig: signal.signal(sig, interrupted)\n                    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}\n    try:\n        result = verify_candidate(Path(args.image), args.kernel, **verification)\n    except VerifyError as exc:\n        print(json.dumps({\'status\': \'failed\', \'reason\': str(exc)}, sort_keys=True), file=sys.stderr)\n        return 1\n    except Exception:\n        # Builder and parser exceptions can contain archive-controlled names.\n        # Keep the public failure message fixed rather than leaking such bytes.\n        print(\'{"status":"failed","reason":"candidate exitrd verification failed"}\', file=sys.stderr)\n        return 1\n    finally:\n        for sig, handler in old_handlers.items():\n            signal.signal(sig, handler)\n    print(json.dumps(result, sort_keys=True, separators=(\',\', \':\')))\n    return 0\n\n\nif __name__ == \'__main__\':\n    raise SystemExit(main())\n', 'header-verify.sh': '#!/bin/bash\n# Verify a controlled trial output or the normal maintenance candidate.\nverify_image() (\n    set -o pipefail\n    local ds_image="${2:-$DS_RAM/prova-$1.img}"\n    local ds_actual ds_expected ds_magic\n    ds_fresh_header || return\n    [[ -f $ds_image && ! -L $ds_image ]] || { ds_error \'RAM candidate image is missing.\'; return 1; }\n    # lsinitrd extracts an embedded initramfs before reading individual members.\n    ds_magic=$(od -An -tx1 -N6 -- "$ds_image") || return\n    ds_magic=${ds_magic//[[:space:]]/}\n    [[ $ds_magic != 4d5a* ]] || { ds_error \'Expected a standalone initramfs, found a UEFI image.\'; return 1; }\n    # dracut 103 dispatches raw CRC (070702) to xzcat. Enable pass-through\n    # only for this exact main archive, after an optional early newc (070701).\n    unset XZ_DEFAULTS XZ_OPT || return\n    if [[ $ds_magic == 303730373031 && -x /usr/lib/dracut/skipcpio ]]; then\n        # Drain the probe once so pipefail preserves genuine skipcpio errors.\n        ds_magic=$(/usr/lib/dracut/skipcpio "$ds_image" | { od -An -tx1 -N6 && cat >/dev/null; }) || return\n        ds_magic=${ds_magic//[[:space:]]/}\n    fi\n    if [[ $ds_magic == 303730373032 ]]; then export XZ_DEFAULTS=--force; fi\n    # Keep extraction under the verified mount, including with older common.sh.\n    export TMPDIR="$DS_RAM"\n    lsinitrd -f luks/header.img "$ds_image" | cmp -s "$DS_RAM/header.img" - || {\n        ds_error \'Cannot verify the candidate header against the original.\'; return 1;\n    }\n    ds_actual=$(lsinitrd -f etc/crypttab "$ds_image" | sha256sum) || return\n    ds_expected=$(ds_image_crypttab | sha256sum) || return\n    [[ $ds_actual == "$ds_expected" ]] || {\n        ds_error \'The candidate crypttab is incorrect.\'; return 1;\n    }\n    lsinitrd -f usr/lib/dracut/modules.txt "$ds_image" | awk \'\n        BEGIN {\n            n = split("crypt systemd-cryptsetup i18n qubes-pciback datashur-maint", modules)\n            for (i = 1; i <= n; i++) missing[modules[i]] = 1\n        }\n        { delete missing[$0] }\n        END {\n            for (module in missing) {\n                print "DATASHUR: Required module missing: " module\n                exit 1\n            }\n        }\' >&2\n)\n', 'stage-exitrd.sh': '#!/bin/bash\n# Dracut sources this hook. The worker owns its traps and temporary mounts.\n# The worker checks dracut\'s view while it can still identify its own mounts.\nif [[ ${BASH_SOURCE[0]} != "$0" || ( ${1:-} != --prepare && ${1:-} != --isolated ) ]]; then\n    (\n        export PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C\n        if bash "${BASH_SOURCE[0]}" --prepare "$BASHPID"; then\n            printf \'<6>v56-exitrd: READY: clean standard shutdown environment retained in RAM\\n\' >/dev/kmsg || :\n            exit 0\n        else\n            reason="preparation worker exited with status $?"\n        fi\n        printf \'<3>v56-exitrd: NOT READY: %s\\n\' "$reason" >/dev/kmsg || :\n        printf \'v56-exitrd: NOT READY: %s\\n\' "$reason" >&2\n    ) || :\n    return 0 2>/dev/null || exit 0\nfi\n\n# Only the previously observed root may remain in either namespace. A failed\n# query is inconclusive, even when findmnt printed a plausible ID.\nbare_published_root() {\n    local caller=$1 target=$2 worker_id=$3 caller_root=$4 current\n    current=$(findmnt -nro ID -R -M "$target") && [[ $current == "$worker_id" ]] &&\n        current=$(findmnt -nro ID,OPT-FIELDS --task "$caller" -R -M "$target") &&\n        [[ $current == "$caller_root" ]]\n}\n\ncaller_mounts_ready() {\n    local caller=$1 target=$2 keep_log=$3 rows flags path\n    rows=$(findmnt -nro VFS-OPTIONS,TARGET --task "$caller" -R -M "$target") || return 1\n    {\n        read -r flags path && [[ $path == "$target" && -n $flags && ,$flags, != *,noexec,* ]] || return 1\n        if [[ $keep_log == 1 ]]; then\n            read -r flags path && [[ $path == "$target/log" ]] || return 1\n        fi\n        ! read -r flags path\n    } <<< "$rows"\n}\n\nrestore_retained_log() {\n    local caller=$1 target=$2 worker_id=$3 caller_root=$4 source=$5\n    mount --no-canonicalize --bind "$source" "$stage" || return 1\n    if mount --make-private "$stage" &&\n       bare_published_root "$caller" "$target" "$worker_id" "$caller_root" &&\n       [[ -d $target/log && ! -L $target/log && $target/log -ef /proc/$caller/root$target/log ]] &&\n       mount --move "$stage" "$target/log"; then\n        return 0\n    fi\n    umount "$stage" || :\n    return 1\n}\n\npublish_exitrd() {\n    local caller=$1 target=$2 staged_ids root_id current_ids layout caller_layout caller_root\n    local view="/proc/$caller/root$target" stock=/proc/self/fd/3 owned=/proc/self/fd/4\n    # MS_MOVE preserves the worker\'s mount IDs. Propagation gives dracut\'s\n    # replica different IDs, but preserves the filesystem, root and log bind.\n    staged_ids=$(findmnt -nro ID -R -M "$stage") || return 1\n    root_id=${staged_ids%%$\'\\n\'*}\n    mount --move "$stage" "$target" || return 1\n    published=1\n    if [[ $view -ef $owned && $view/log -ef /proc/self/fd/5 && -s $view/.v56-pending/READY ]] &&\n       cmp -s /usr/lib/v56-exitrd/payload.sha256 "$view/.v56-pending/READY"; then\n        # A mount on another directory can hide verified files. Check the\n        # complete list in dracut\'s namespace, where shutdown will use them.\n        if caller_mounts_ready "$caller" "$target" "$log_bound"; then\n            # All three public names now resolve together, including in\n            # propagated replicas of the same tmpfs. The open fd pins our mount.\n            if mv -T -- "$owned/.v56-pending" "$owned/.v56-ready"; then\n                return 0\n            fi\n            reason=\'could not enable the verified shutdown environment\'\n        else\n            reason=\'could not confirm an executable shutdown mount tree in dracut\'\n        fi\n    else\n        reason=\'published shutdown root or log is not visible to dracut or its READY record differs\'\n    fi\n    # Stock dracut can safely unpack only into the original directory. Its\n    # marker stays beneath this mount and reappears if we can unmount it.\n    # A rejected tree has never exposed its entry points or READY, even if\n    # it has since become read-only and neither unlink nor unmount is possible.\n    exec 5<&-\n    if [[ $view -ef $owned ]] &&\n       current_ids=$(findmnt -nro ID -R -M "$target") && [[ $current_ids == "$staged_ids" ]] &&\n       caller_root=$(findmnt -nro ID,OPT-FIELDS --task "$caller" -R -M "$target") && [[ -n $caller_root ]] &&\n       layout=$(findmnt -nro TARGET,MAJ:MIN,FSROOT,OPT-FIELDS -R -M "$target") &&\n       caller_layout=$(findmnt -nro TARGET,MAJ:MIN,FSROOT,OPT-FIELDS --task "$caller" -R -M "$target") &&\n       [[ $layout == "$caller_layout" ]]; then\n        caller_root=${caller_root%%$\'\\n\'*}\n        exec 4<&-\n        # An ordinary unmount propagates back through shared /run. Refuse an\n        # unexpected stack or descendant and leave the original log untouched.\n        if [[ $log_bound == 0 ]] || umount "$target/log"; then\n            if bare_published_root "$caller" "$target" "$root_id" "$caller_root" && umount "$target"; then\n                if [[ $view -ef $stock ]]; then\n                    reason+=" (original shutdown directory restored)"\n                    return 1\n                fi\n            elif [[ $log_bound == 1 ]]; then\n                # Either the check or the root unmount failed after the log\n                # was detached. Recheck both namespaces before returning it.\n                if restore_retained_log "$caller" "$target" "$root_id" "$caller_root" "$stock/log"; then\n                    reason+="; original boot log restored"\n                else\n                    reason+="; could not restore the retained boot log"\n                fi\n            fi\n        fi\n    fi\n    reason+=" (could not safely restore the original shutdown directory)"\n    return 1\n}\n\nprepare_exitrd() {\n    set -eu\n    umask 077\n    export PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C\n    holder=\'\'\n    stage=\'\'\n    holder_mounted=0\n    stage_mounted=0\n    log_bound=0\n    published=0\n    reason=\'preparation interrupted\'\n    cleanup() {\n        local rc=$? cleanup_failed=0\n        trap - EXIT\n        trap \'\' HUP INT TERM\n        if [[ $published != 1 ]]; then\n            # A signal can arrive after mount succeeds but before the shell\n            # records its status. Inspect only our private staging paths.\n            if [[ -n $stage && -d $stage/log && ! -L $stage/log ]] && { [[ $log_bound == 1 ]] || mountpoint -q -- "$stage/log"; }; then\n                umount "$stage/log" || cleanup_failed=1\n            fi\n            if [[ -n $stage ]] && { [[ $stage_mounted == 1 ]] || mountpoint -q -- "$stage"; }; then\n                umount "$stage" || cleanup_failed=1\n            fi\n        fi\n        # Never recursively remove a mount tree, or touch the published mount.\n        # A failed unmount can leave private staging in RAM, not a partial exitrd.\n        if [[ -n $stage ]]; then\n            rmdir "$stage" 2>/dev/null || cleanup_failed=1\n        fi\n        if [[ -n $holder ]] && { [[ $holder_mounted == 1 ]] || mountpoint -q -- "$holder"; }; then\n            umount "$holder" || cleanup_failed=1\n        fi\n        if [[ -n $holder ]]; then\n            rmdir "$holder" 2>/dev/null || cleanup_failed=1\n        fi\n        if [[ $rc != 0 ]]; then\n            printf \'<3>v56-exitrd: NOT READY: %s (status %s)\\n\' "$reason" "$rc" >/dev/kmsg || :\n            printf \'v56-exitrd: NOT READY: %s\\n\' "$reason" >&2\n        fi\n        if [[ $cleanup_failed == 1 ]]; then\n            printf \'<4>v56-exitrd: staging cleanup incomplete; no forced unmount performed\\n\' >/dev/kmsg || :\n            printf \'v56-exitrd: staging cleanup incomplete; no forced unmount performed\\n\' >&2\n        fi\n        exit "$rc"\n    }\n    trap cleanup EXIT\n    trap \'exit 1\' HUP INT TERM\n    fail() { reason=$1; exit 1; }\n    local fs opts propagation\n    read_mount_options() {\n        local row\n        row=$(findmnt -nro FSTYPE,OPTIONS,PROPAGATION "$@") || return 1\n        [[ -n $row && $row != *$\'\\n\'* ]] || return 1\n        read -r fs opts propagation <<<"$row"\n    }\n\n    [[ -d /run && ! -L /run ]] || fail \'/run is not a real directory\'\n    fs=$(findmnt -nro FSTYPE -T /run) && [[ $fs == tmpfs ]] || fail \'/run is not tmpfs\'\n    # Relabeling for an SELinux-enabled host is deliberately not implemented.\n    [[ ! -e /sys/fs/selinux/enforce ]] || fail \'SELinux support requires a separate review\'\n    read -r bootargs </proc/cmdline || fail \'kernel command line could not be read\'\n    # dracut-getarg understands quoted argument names; plain shell word\n    # splitting below does not. Reject quoted arguments instead of overlooking\n    # a quoted emergency-shell override.\n    case "$bootargs" in\n        *\\"*|*\\\'*) fail \'quoted kernel arguments need a separate review\' ;;\n    esac\n    for arg in $bootargs; do\n        case "$arg" in\n            rd.break|rd.break=*|rdbreak|rdbreak=*|rd.shell|rd.shell=*|rdshell|rdshell=*|rd.emergency|rd.emergency=*)\n                fail \'shutdown debug/emergency override in kernel command line\' ;;\n        esac\n    done\n    [[ ! -L /run/initramfs ]] || fail \'initramfs path is a symlink\'\n    mkdir -p /run/initramfs || fail \'shutdown directory could not be created\'\n    if mountpoint -q /run/initramfs; then\n        fail \'another shutdown environment is already mounted\'\n    else\n        [[ $? == 32 ]] || fail \'could not check the shutdown mount point\'\n    fi\n    [[ ! -e /run/initramfs/bin/sh && ! -L /run/initramfs/bin/sh &&\n       ! -e /run/initramfs/shutdown && ! -L /run/initramfs/shutdown ]] || fail \'another shutdown environment already exists\'\n    # Preserve only the known log directory and the optional preparation marker.\n    for path in /run/initramfs/* /run/initramfs/.[!.]* /run/initramfs/..?*; do\n        [[ -e $path || -L $path ]] || continue\n        case "$path" in\n            /run/initramfs/log) [[ -d $path && ! -L $path ]] || fail \'invalid boot log path\' ;;\n            /run/initramfs/.need_shutdown)\n                [[ -f $path && ! -L $path ]] || fail \'invalid preparation marker\'\n                ;;\n            *) fail \'unexpected content in existing shutdown directory\' ;;\n        esac\n    done\n    # The archive was generated and path-audited at build time; Heads signs the\n    # containing initramfs. This hash also detects a mismatched/incomplete copy.\n    reason=\'payload hash check failed\'\n    (cd /usr/lib/v56-exitrd && sha256sum --status -c payload.sha256) || fail "$reason"\n\n    # Linux forbids MS_MOVE from a shared parent, but allows a private mount\n    # to be moved onto a shared destination. Give the payload its own private\n    # parent; never change propagation on /, /run or the original boot logs.\n    # https://docs.kernel.org/filesystems/sharedsubtree.html (Move semantics)\n    # A mount under a shared parent propagates before --make-rprivate can\n    # isolate it. Only create staging on a writable, non-sharing RAM mount.\n    for parent in /run /usr/lib/v56-exitrd /dev; do\n        [[ -d $parent && ! -L $parent ]] || continue\n        read_mount_options -T "$parent" || continue\n        case "$fs" in tmpfs|ramfs|rootfs|devtmpfs) ;; *) continue ;; esac\n        case "$propagation" in private|slave|unbindable) ;; *) continue ;; esac\n        [[ ,$opts, == *,rw,* ]] || continue\n        if holder=$(mktemp -d "$parent/v56-exitrd-stage.XXXXXX"); then break; fi\n        holder=\'\'\n    done\n    if [[ -z $holder ]]; then\n        # The final mount can propagate back to dracut through shared /run.\n        # Privatize only the worker\'s copy of /dev before creating any mount.\n        # Replacing this process preserves the PID that receives cancellation.\n        reason=\'no writable non-shared RAM mount for staging\'\n        [[ $1 == --prepare && -d /dev && ! -L /dev ]] || fail "$reason"\n        read_mount_options -M /dev || fail "$reason"\n        [[ $fs == tmpfs || $fs == devtmpfs ]] && [[ ,$opts, == *,rw,* && ,$propagation, == *,shared,* ]] ||\n            fail "$reason"\n        propagation=$(findmnt -nro PROPAGATION -M /run) || fail "$reason"\n        [[ ,$propagation, == *,shared,* ]] || fail "$reason"\n        exec unshare --mount --propagation unchanged bash -c \'\n            mount --make-private "$1" || exit 1\n            exec bash "$2" --isolated "$3"\n        \' stage-exitrd /dev "${BASH_SOURCE[0]}" "$2"\n    fi\n    mount -t tmpfs -o size=1M,noswap,nodev,nosuid,noexec,mode=0700 tmpfs "$holder" || fail \'could not allocate staging parent\'\n    holder_mounted=1\n    mount --make-rprivate "$holder" || fail \'could not isolate staging parent\'\n    read_mount_options -M "$holder" || fail \'staging parent could not be verified\'\n    [[ $fs == tmpfs && ,$opts, == *,noswap,* && ,$opts, == *,nodev,* &&\n       ,$opts, == *,nosuid,* && ,$opts, == *,noexec,* && $propagation == private ]] || fail \'unexpected staging parent options or propagation\'\n    stage="$holder/payload"\n    mkdir "$stage" || fail \'payload mount directory could not be created\'\n    reason=\'could not allocate nonswappable shutdown memory\'\n    mount -t tmpfs -o size=256M,noswap,nodev,nosuid,mode=0700 tmpfs "$stage" || fail "$reason"\n    stage_mounted=1\n    read_mount_options -M "$stage" || fail \'shutdown memory mount could not be verified\'\n    [[ $fs == tmpfs && ,$opts, == *,noswap,* && ,$opts, == *,nodev,* &&\n       ,$opts, == *,nosuid,* && ,$opts, != *,noexec,* && $propagation == private ]] || fail \'unexpected shutdown memory options or propagation\'\n    reason=\'payload extraction failed\'\n    (cd "$stage" && cpio --quiet --extract --make-directories --no-absolute-filenames < /usr/lib/v56-exitrd/payload.cpio) || fail "$reason"\n    reason=\'shutdown files did not pass integrity checks\'\n    (cd "$stage" && sha256sum --status -c etc/v56-exitrd/SHA256SUMS) || fail "$reason"\n    for path in bin/sh shutdown usr/sbin/cryptsetup usr/sbin/dmsetup; do\n        [[ -x $stage/$path ]] || fail "missing shutdown executable: $path"\n    done\n    for path in secret.key luks etc/crypttab etc/shadow; do\n        [[ ! -e $stage/$path && ! -L $stage/$path ]] || fail "unexpected unlock material: $path"\n    done\n    [[ -d $stage/log && ! -L $stage/log ]] || fail \'invalid payload log directory\'\n    [[ -f $stage/etc/cmdline.d/00-v56-exitrd.conf ]] || fail \'missing shutdown emergency policy\'\n    [[ $(cat "$stage/etc/cmdline.d/00-v56-exitrd.conf") == \'rd.shell=0 rd.emergency=poweroff\' ]] || fail \'invalid shutdown emergency policy\'\n    # Do not run a second systemd or the shutdown script as a boot-time test.\n    reason=\'shutdown shell could not start\'\n    chroot "$stage" /bin/sh -c \':\' || fail "$reason"\n    if [[ -d /run/initramfs/log ]]; then\n        reason=\'could not preserve existing boot logs\'\n        mount --bind /run/initramfs/log "$stage/log" || fail "$reason"\n        log_bound=1\n        # A bind from a shared /run inherits its peer group. Isolate only this\n        # new bind so it cannot propagate staging operations to the original.\n        mount --make-private "$stage/log" || fail \'could not isolate retained boot log mount\'\n        propagation=$(findmnt -nro PROPAGATION -M "$stage/log") && [[ $propagation == private ]] ||\n            fail \'retained boot log propagation not verified\'\n    fi\n    reason=\'could not publish complete shutdown environment\'\n    # Keep the verified inodes. Relative links still work after the move and\n    # after switch-root, including when bin is itself a link to usr/bin.\n    local pending="$stage/.v56-pending" ready="$stage/.v56-ready"\n    mkdir "$pending" && [[ ! -e $ready && ! -L $ready ]] || fail "$reason"\n    ln -L -- "$stage/shutdown" "$pending/shutdown" && ln -L -- "$stage/bin/sh" "$pending/sh" ||\n        fail \'could not retain verified shutdown entry points\'\n    ln -srfT -- "$ready/shutdown" "$stage/shutdown" && ln -srfT -- "$ready/sh" "$stage/bin/sh" &&\n        ln -srT -- "$ready/READY" "$stage/etc/v56-exitrd/READY" || fail "$reason"\n    cp /usr/lib/v56-exitrd/payload.sha256 "$pending/READY" || fail \'readiness record could not be created\'\n    [[ -s $pending/READY ]] && cmp -s /usr/lib/v56-exitrd/payload.sha256 "$pending/READY" ||\n        fail \'staged READY record differs\'\n    # Keep the original root and the prepared directories open across MS_MOVE.\n    # Scoped redirections also release partial acquisitions if an open fails.\n    # Ignore catchable signals until publication or rollback has finished.\n    trap \'\' HUP INT TERM\n    publish_exitrd "$2" /run/initramfs 3</run/initramfs 4<"$stage" 5<"$stage/log" || fail "$reason"\n}\nprepare_exitrd "$1" "${2:-$PPID}"\n', 'module-setup.sh': '#!/bin/bash\n# Independent addon: the existing datashur-maint module remains unchanged.\n# Optional until the tested integration is explicitly enabled. Installing this\n# directory alone must not change unrelated kernel updates during the trial.\ncheck() { return 255; }\ndepends() { echo \'datashur-maint\'; return 0; }\ninstallkernel() {\n    if [[ ${kernel_only:-} == yes ]]; then\n        dfatal \'V56 exitrd requires a full initramfs build to include the shutdown tools.\'\n        return 1\n    fi\n}\nv56_exitrd_check_includes() {\n    local dest target name protected src previous has_alias idx\n    local -a alias_roots=()\n    for idx in "${!include_target[@]}"; do\n        dest=${include_target[idx]}\n        IFS= read -r -d \'\' target < <(readlink -mz -- "$initdir/$dest") || return 1\n        # inst_hook installs under /var. An overlay above the compatibility\n        # link at /lib/dracut/hooks can reach the same pre-pivot hook.\n        for name in etc/crypttab luks/header.img usr/lib/v56-exitrd/{payload.cpio,payload.sha256,metadata.json} \\\n                var/lib/dracut/hooks/pre-pivot/98-stage-exitrd.sh lib/dracut; do\n            protected=$(readlink -m -- "$initdir/$name") || return 1\n            if [[ $protected == "$target" || $protected == "$target/"* ]]; then\n                dfatal "V56 exitrd: --include target \'$dest\' overlaps the shutdown payload or its boot hook."\n                return 1\n            fi\n        done\n        # Current maintenance already inspected the individual source members.\n        # With a legacy library, only admit independent directory trees when\n        # a source supplies links. No new helper is required on the old host.\n        src=${include_src[idx]:-}\n        [[ -n $src && -n $dest ]] || continue\n        declare -F ds_guard_include_layout >/dev/null && continue\n        [[ $target == "$initdir/"* ]] || { dfatal \'--include escapes the build tree\'; return 1; }\n        include_target[idx]=/${target#"$initdir/"}\n        [[ $dest != */ ]] || include_target[idx]+=/\n        for previous in "${alias_roots[@]}"; do\n            if [[ $target == "$previous" || $target == "$previous/"* || $previous == "$target/"* ]]; then\n                dfatal \'--include overlaps an earlier source containing links on this legacy installation\'\n                return 1\n            fi\n        done\n        if [[ -d $src ]]; then\n            [[ -z ${dracutsysrootdir:-} || ( $dracutsysrootdir == / && $src == /* ) ]] || {\n                dfatal \'--include source and sysroot differ\'; return 1;\n            }\n            if [[ -d $target ]]; then\n                has_alias=$(find "$target" \\( -type l -o -type f -links +1 \\) -printf x -quit) || return 1\n                [[ -z $has_alias ]] || { dfatal \'--include destination tree contains links\'; return 1; }\n            fi\n            has_alias=$(find -H "$src" -type l -printf x -quit) || return 1\n            [[ -z $has_alias ]] || alias_roots+=("$target")\n        elif [[ -L $src ]]; then\n            alias_roots+=("$target")\n        fi\n    done\n    return 0\n}\nv56_exitrd_finish_work() {\n    local work=$1 saved\n    rm -f -- "$work/builder/raw.cpio" "$work/payload.cpio" &&\n        rm -rf -- "$work/builder/tmp" || return 1\n    if [[ -z ${V56_EXITRD_SCRATCH:-} ]]; then\n        # The outer dracut EXIT trap owns the work until only diagnostics\n        # remain. Preserve those under a fresh private name in maintenance RAM.\n        if saved=$(mktemp -d "$DS_RAM/tmp/v56-exitrd.XXXXXX"); then\n            mv -T -- "$work" "$saved" && return 0\n            rmdir -- "$saved" || :\n        fi\n        dwarn "V56 exitrd: could not retain diagnostic files from $work"\n    fi\n    return 0\n}\nv56_exitrd_fatal() {\n    # A controlled trial removes its scratch after stopping its entire group.\n    if [[ -n ${1:-} && -z ${V56_EXITRD_SCRATCH:-} ]]; then\n        v56_exitrd_finish_work "$1"\n    fi\n    dfatal \'V56 exitrd: incomplete shutdown payload; image build aborted.\'\n    # dracut103 does not act on module_install\'s return status. Returning 1\n    # would allow a seemingly successful candidate without the new component.\n    exit 1\n}\ninstall() {\n    local work work_parent scratch dracut_tmp\n    local -a builder_options=()\n    . /usr/local/lib/datashur-maint/common.sh || v56_exitrd_fatal\n    if declare -F ds_build_lock >/dev/null; then\n        ds_build_lock || v56_exitrd_fatal\n    else\n        # The standalone installer also supports older datashur libraries.\n        # Their build guard accepts UEFI containers and driverless boot images.\n        if [[ ${uefi:-} == yes ]]; then\n            dfatal \'V56 exitrd requires a standalone initramfs; disable UEFI image generation.\'\n            exit 1\n        fi\n        if [[ ${no_kernel:-} == yes ]]; then\n            dfatal \'V56 exitrd requires a full boot image; disable --no-kernel.\'\n            exit 1\n        fi\n        # Direct dracut and the controlled trial still use the same lock inode.\n        local lock=/run/datashur-maint.lock fd=${DS_LOCK_FD:-} inherited saved_umask\n        [[ ! -L $lock && ( ! -e $lock || -f $lock ) ]] || v56_exitrd_fatal\n        if [[ -e $lock && $(stat -Lc \'%u:%a:%h\' "$lock") != "$EUID:600:1" ]]; then\n            dfatal \'Invalid maintenance lock file. For a legacy public lock, stop maintenance, reboot and retry on fresh /run.\'\n            v56_exitrd_fatal\n        fi\n        if [[ ! $fd =~ ^[0-9]+$ || ! /proc/self/fd/$fd -ef $lock ]]; then\n            # Older CLIs pass the locked open file description to dracut\n            # without exporting its number. A second open cannot reuse it.\n            fd=\n            for inherited in /proc/self/fd/[0-9]*; do\n                if [[ $inherited -ef $lock ]] && flock -n "${inherited##*/}"; then\n                    fd=${inherited##*/}\n                    break\n                fi\n            done\n            if [[ -z $fd ]]; then\n                saved_umask=$(umask)\n                umask 077\n                exec {fd}>>"$lock" || v56_exitrd_fatal\n                umask "$saved_umask"\n            fi\n        fi\n        [[ $(stat -Lc \'%u:%a:%h\' "/proc/self/fd/$fd") == "$EUID:600:1" ]] || {\n            dfatal \'Invalid maintenance lock file. For a legacy public lock, stop maintenance, reboot and retry on fresh /run.\'\n            v56_exitrd_fatal\n        }\n        flock -n "$fd" || v56_exitrd_fatal\n        # Legacy datashur libraries lack the private-lock check. The current\n        # trial\'s exclusive creator may already have established provenance.\n        if ! command cmp -s -- "/proc/self/fd/$fd" <(printf \'%s\\n\' \'datashur-maint: created private v1\'); then\n            /usr/bin/python3 -I - "$fd" <<\'PY_LOCK\' || v56_exitrd_fatal\nimport fcntl, signal, sys\nsignal.signal(signal.SIGIO, signal.SIG_IGN)\nfd = int(sys.argv[1])\ntry:\n    fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_WRLCK)\n    fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_UNLCK)\nexcept OSError as exc:\n    sys.exit(f\'Cannot verify private maintenance lock. Close other users of the lock or reboot \'\n             f\'and start the updated tool first. {exc}\')\nPY_LOCK\n        fi\n        export DS_LOCK_FD=$fd\n    fi\n    ds_build_guard || v56_exitrd_fatal\n    v56_exitrd_check_includes || v56_exitrd_fatal\n    dracut_tmp=$(readlink -e -- "${DRACUT_TMPDIR:-}") || v56_exitrd_fatal\n    [[ -d $dracut_tmp && $dracut_tmp == "$DS_RAM/tmp/"* ]] || v56_exitrd_fatal\n    work_parent=$dracut_tmp\n    if [ -n "${V56_EXITRD_SCRATCH:-}" ]; then\n        # A controlled trial owns this parent and removes it after stopping the\n        # whole build process group, including when SIGKILL bypasses fatal().\n        scratch=$(readlink -e -- "$V56_EXITRD_SCRATCH") || v56_exitrd_fatal\n        [[ -d $scratch && $scratch == "$DS_RAM/tmp/"* && $dracut_tmp == "$scratch/"* ]] || v56_exitrd_fatal\n        work_parent=$scratch\n        builder_options=(--supervised)\n    fi\n    work=$(mktemp -d "$work_parent/v56-exitrd.XXXXXX") || v56_exitrd_fatal\n    # The builder creates a separate generic environment, never a copy of this\n    # initdir (which contains the detached LUKS header).\n    /usr/bin/python3 -I /usr/local/lib/v56-exitrd/payload-builder.py build \\\n        --work "$work" --output "$work/payload.cpio" \\\n        --manifest "$work/metadata.json" --kernel "$kernel" "${builder_options[@]}" || v56_exitrd_fatal "$work"\n    inst_dir /usr/lib/v56-exitrd || v56_exitrd_fatal "$work"\n    inst_simple "$work/payload.cpio" /usr/lib/v56-exitrd/payload.cpio || v56_exitrd_fatal "$work"\n    inst_simple "$work/metadata.json" /usr/lib/v56-exitrd/metadata.json || v56_exitrd_fatal "$work"\n    (cd "$work" && sha256sum payload.cpio) > "$initdir/usr/lib/v56-exitrd/payload.sha256" || v56_exitrd_fatal "$work"\n    inst_multiple bash cpio sha256sum cmp mount umount mountpoint findmnt unshare \\\n        mkdir rmdir mktemp chroot cat cp ln mv rm || v56_exitrd_fatal "$work"\n    inst_hook pre-pivot 98 "$moddir/stage-exitrd.sh" || v56_exitrd_fatal "$work"\n    # The installed payload and its checksum are complete. Keep the small\n    # diagnostics, without retaining a second pair of archives for each build.\n    v56_exitrd_finish_work "$work" || v56_exitrd_fatal\n}\n'}
BASELINE_PROFILES = [{'name': 'original-v56', 'common_sha256': '16aca3af98b02c9761c21abfa0c1196a03f81a0ad6413d6c9c7d16ef892af0a0', 'files': {'/usr/local/sbin/datashur-maint': 'e61728e43425d9f2eeea1c886ec91b30d3749a0c6440c20905b732197d6e9b1d', '/usr/lib/dracut/modules.d/99datashur-maint/module-setup.sh': 'b6d2f4187bdeb0bcd8319b27ab3a4943d5fa1a56212b0fb9d0f07782d3ec53af', '/etc/dracut.conf.d/99-datashur-maint.conf': '63ed9879703da3253a136c3fd1c4043457bb032bef96e8b09f57ad3e555d42b7'}}, {'name': 'reviewed-public', 'common_sha256': 'c06ba33328f0cfb378735597a43b0ec259c0c36425ca776072f476a9e91b63f1', 'files': {'/usr/local/sbin/datashur-maint': '6b26a61d033c97b72805ab42bb1ed1e7cd9463c993be0647279333c104f61feb', '/usr/lib/dracut/modules.d/99datashur-maint/module-setup.sh': 'b6d2f4187bdeb0bcd8319b27ab3a4943d5fa1a56212b0fb9d0f07782d3ec53af', '/etc/dracut.conf.d/99-datashur-maint.conf': '63ed9879703da3253a136c3fd1c4043457bb032bef96e8b09f57ad3e555d42b7'}}, {'name': 'reviewed-r6', 'common_sha256': 'c06ba33328f0cfb378735597a43b0ec259c0c36425ca776072f476a9e91b63f1', 'files': {'/usr/local/sbin/datashur-maint': '6b26a61d033c97b72805ab42bb1ed1e7cd9463c993be0647279333c104f61feb', '/usr/lib/dracut/modules.d/99datashur-maint/module-setup.sh': 'b6d2f4187bdeb0bcd8319b27ab3a4943d5fa1a56212b0fb9d0f07782d3ec53af', '/etc/dracut.conf.d/99-datashur-maint.conf': '954a7cc327aa59a8f0244dfd1144ab849251ff368bb35ee2457686cf7ebecb14'}}, {'name': 'reviewed-r6-hardened', 'common_sha256': '7a475afb02b3ed0917810386639147cf2f0e4e69a1d1b5b082ccb040601b4450', 'files': {'/usr/local/sbin/datashur-maint': 'e99468d2dd21af85c2f8abc7b968c1ade0bc17bf63e73b3bad070f95ffba4e4b', '/usr/lib/dracut/modules.d/99datashur-maint/module-setup.sh': 'fd8a065f69f48ad80a2b394fd5f276554e3c2171f7040844c03b489cc22eec3f', '/etc/dracut.conf.d/99-datashur-maint.conf': '3fec67911998f8fc193304c90abe79f83a96c556776e15fc043c52db27c7e11c'}}, {'name': 'published-f8f745e', 'common_sha256': '7a475afb02b3ed0917810386639147cf2f0e4e69a1d1b5b082ccb040601b4450', 'files': {'/usr/local/sbin/datashur-maint': '4900f72e9082079eed90ef11259c8bea328c88b718715094bd7d7bafbef66d0c', '/usr/lib/dracut/modules.d/99datashur-maint/module-setup.sh': '5f5bcc4d15dc66817f5b9e18aad45b42e7e4886cd0dcbfe5519a1e2519d67c65', '/etc/dracut.conf.d/99-datashur-maint.conf': '3fec67911998f8fc193304c90abe79f83a96c556776e15fc043c52db27c7e11c'}}, {'name': 'published-r36', 'common_sha256': '7a475afb02b3ed0917810386639147cf2f0e4e69a1d1b5b082ccb040601b4450', 'files': {'/usr/local/sbin/datashur-maint': '40003e5a93ae356a33f01b9457bb554c947541859fe541aafa1070a84570c759', '/usr/lib/dracut/modules.d/99datashur-maint/module-setup.sh': '5f5bcc4d15dc66817f5b9e18aad45b42e7e4886cd0dcbfe5519a1e2519d67c65', '/etc/dracut.conf.d/99-datashur-maint.conf': '3fec67911998f8fc193304c90abe79f83a96c556776e15fc043c52db27c7e11c'}}]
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
