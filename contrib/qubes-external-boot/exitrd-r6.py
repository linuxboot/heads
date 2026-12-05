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

FILES = {'payload-builder.py': '#!/usr/bin/python3\n"""Build a clean, uncompressed dracut-103 shutdown payload in noswap tmpfs.\n\nThis builds tools only. It never activates an image, runs shutdown, or opens a\nvolume. The archive verifier is pure Python and never extracts its input.\nReviewed upstream: dracut-ng tag 103 dracut.sh, dracut-init.sh and modules\n99base, 99shutdown, 90dm, 95udev-rules, 90crypt (provider selection only).\n"""\n\nimport argparse\nimport hashlib\nimport json\nimport os\nimport posixpath\nfrom pathlib import Path, PurePosixPath\nimport re\nimport resource\nimport stat\nimport struct\nimport subprocess\nimport sys\nfrom dataclasses import dataclass, replace\n\n\nclass BuildError(Exception):\n    pass\n\n\nMODULES = {"base", "shutdown", "dm", "udev-rules"}\nREQUIRED = ("bin/sh", "shutdown", "usr/sbin/cryptsetup", "usr/sbin/dmsetup",\n            "usr/bin/mount", "usr/bin/umount", "usr/bin/mountpoint",\n            "usr/bin/findmnt", "usr/bin/grep", "usr/bin/mkdir", "usr/bin/rmdir",\n            "usr/bin/mktemp", "usr/bin/readlink", "usr/bin/cpio",\n            "usr/bin/sha256sum", "usr/bin/cat", "usr/bin/stat", "usr/bin/sleep",\n            "usr/bin/timeout", "usr/sbin/losetup", "usr/sbin/poweroff",\n            "usr/sbin/reboot", "usr/sbin/halt")\nEXTRA_TOOLS = "cryptsetup cpio sha256sum mountpoint findmnt grep rmdir mktemp"\nCHECKSUMS = "etc/v56-exitrd/SHA256SUMS"\nMETADATA = "etc/v56-exitrd/metadata.json"\nEMERGENCY_POLICY = "etc/cmdline.d/00-v56-exitrd.conf"\nEMERGENCY_CONTENT = b"rd.shell=0 rd.emergency=poweroff\\n"\nSYSTEMD_CONFIG = "etc/conf.d/systemd.conf"\n# dracut 103 generates these four literal assignments even when only\n# udev-rules is included. Check the bytes; never source this configuration.\nSYSTEMD_CONFIGURATIONS = {\n    (f\'systemdutildir="{util_dir}"\\n\'\n     f\'systemdsystemunitdir="{unit_dir}"\\n\'\n     \'systemdsystemconfdir="/etc/systemd/system"\\n\'\n     \'systemdnetworkconfdir="/etc/systemd/network"\\n\').encode("ascii"): util_dir\n    for util_dir in ("/lib/systemd", "/usr/lib/systemd")\n    for unit_dir in ("/lib/systemd/system", "/usr/lib/systemd/system")\n}\nCHAR_DEVICES = {"dev/null": (1, 3), "dev/kmsg": (1, 11),\n                "dev/console": (5, 1), "dev/random": (1, 8), "dev/urandom": (1, 9)}\nMAX_BYTES = 128 * 1024 * 1024\nMAX_ENTRIES = 12000\nALLOWED_RAM_ROOTS = (Path("/run/v56-exitrd-build-r3"), Path("/run/datashur-maint/tmp"))\nGENERATED_SETUID_MOUNTS = frozenset({"usr/bin/mount", "usr/bin/umount"})\nSAFE_NAME = re.compile(r"[A-Za-z0-9_+.,:@=-]+\\Z")\nSOURCE_FILES = (\n    "/usr/bin/dracut", "/usr/lib/dracut/dracut-init.sh",\n    "/usr/lib/dracut/dracut-functions.sh",\n    "/usr/lib/dracut/modules.d/99base/module-setup.sh",\n    "/usr/lib/dracut/modules.d/99base/dracut-lib.sh",\n    "/usr/lib/dracut/modules.d/99base/dracut-dev-lib.sh",\n    "/usr/lib/dracut/modules.d/99shutdown/module-setup.sh",\n    "/usr/lib/dracut/modules.d/99shutdown/shutdown.sh",\n    "/usr/lib/dracut/modules.d/90dm/module-setup.sh",\n    "/usr/lib/dracut/modules.d/90dm/dm-shutdown.sh",\n    "/usr/lib/dracut/modules.d/95udev-rules/module-setup.sh",\n)\n\n\n@dataclass(frozen=True)\nclass Entry:\n    name: str\n    mode: int\n    data: bytes = b""\n    rdevmajor: int = 0\n    rdevminor: int = 0\n\n\ndef digest(data):\n    return hashlib.sha256(data).hexdigest()\n\n\ndef canonical_name(name):\n    if name in (".", "./"):\n        return "."\n    if name.startswith("./"):\n        name = name[2:]\n    parts = name.split("/")\n    if not name or name.startswith("/") or any(p in ("", ".", "..") or not SAFE_NAME.fullmatch(p) for p in parts):\n        raise BuildError("Unsafe or unsupported archive pathname")\n    return name\n\n\ndef reviewed_generated_setuid_mount(name, mode, content):\n    # Fedora\'s installed utilities can be setuid. The root-only shutdown\n    # environment needs their executable bytes, not setuid privileges.\n    return (name in GENERATED_SETUID_MOUNTS\n            and mode == stat.S_IFREG | 0o4755\n            and content.startswith(b"\\x7fELF"))\n\n\ndef parse_newc(data, *, allow_generated_setuid=False):\n    """Strict one-archive newc parser; no filesystem access or extraction."""\n    if len(data) > MAX_BYTES:\n        raise BuildError("Payload exceeds size limit")\n    entries, pos = {}, 0\n    while True:\n        if pos + 110 > len(data) or data[pos:pos + 6] != b"070701":\n            raise BuildError("Expected a single uncompressed newc archive")\n        try:\n            values = [int(data[pos + 6 + i * 8:pos + 14 + i * 8], 16) for i in range(13)]\n        except ValueError as exc:\n            raise BuildError("Invalid newc header") from exc\n        _, mode, uid, gid, nlink, _, size, _, _, rmaj, rmin, namesize, check = values\n        if not 1 <= namesize <= 4096 or check or uid or gid:\n            raise BuildError("Unexpected newc ownership, name length or checksum")\n        pos += 110\n        rawname = data[pos:pos + namesize]\n        if len(rawname) != namesize or not rawname.endswith(b"\\0") or b"\\0" in rawname[:-1]:\n            raise BuildError("Malformed newc pathname")\n        try:\n            name = rawname[:-1].decode("ascii")\n        except UnicodeDecodeError as exc:\n            raise BuildError("Non-ASCII archive pathname") from exc\n        pos = (pos + namesize + 3) & ~3\n        if pos + size > len(data):\n            raise BuildError("Truncated newc member")\n        content = data[pos:pos + size]\n        pos = (pos + size + 3) & ~3\n        if name == "TRAILER!!!":\n            if size or any(data[pos:]):\n                raise BuildError("Unexpected data after newc trailer")\n            return entries\n        name = canonical_name(name)\n        if name in entries or len(entries) >= MAX_ENTRIES:\n            raise BuildError("Duplicate pathname or excessive archive members")\n        kind = stat.S_IFMT(mode)\n        if kind not in (stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK, stat.S_IFCHR):\n            raise BuildError("Unsupported archive object")\n        if kind != stat.S_IFDIR and nlink != 1:\n            raise BuildError("Hard-linked archive members are not supported")\n        if kind in (stat.S_IFDIR, stat.S_IFCHR) and content:\n            raise BuildError("Unexpected object content")\n        if mode & (stat.S_ISUID | stat.S_ISGID):\n            if not (allow_generated_setuid\n                    and reviewed_generated_setuid_mount(name, mode, content)):\n                raise BuildError(f"Privileged mode bits in payload: {name} "\n                                 f"(mode {stat.S_IMODE(mode):04o})")\n        entries[name] = Entry(name, mode, content, rmaj, rmin)\n\n\ndef pack_newc(entries):\n    output = bytearray()\n    for ino, entry in enumerate(list(sorted(entries.values(), key=lambda e: e.name)) + [Entry("TRAILER!!!", 0)], 1):\n        name = entry.name.encode("ascii") + b"\\0"\n        nlink = 2 if stat.S_ISDIR(entry.mode) else 1\n        fields = (ino, entry.mode, 0, 0, nlink, 0, len(entry.data), 0, 0,\n                  entry.rdevmajor, entry.rdevminor, len(name), 0)\n        output.extend(b"070701" + b"".join(f"{v:08x}".encode() for v in fields))\n        output.extend(name)\n        output.extend(b"\\0" * (-len(output) % 4))\n        output.extend(entry.data)\n        output.extend(b"\\0" * (-len(output) % 4))\n    output.extend(b"\\0" * (-len(output) % 512))\n    if len(output) > MAX_BYTES:\n        raise BuildError("Payload exceeds size limit")\n    return bytes(output)\n\n\ndef resolve_entry(entries, name, allow_missing=False):\n    """Resolve links inside the archive, with no host-filesystem resolution."""\n    pending, resolved, visits = name.lstrip("/").split("/"), [], 0\n    while pending:\n        component = pending.pop(0)\n        if component in ("", "."):\n            continue\n        if component == "..":\n            if not resolved:\n                raise BuildError("Archive symlink escapes its root")\n            resolved.pop()\n            continue\n        candidate = "/".join(resolved + [component])\n        entry = entries.get(candidate)\n        if entry and stat.S_ISLNK(entry.mode):\n            visits += 1\n            if visits > 40:\n                raise BuildError("Archive symlink cycle")\n            try:\n                target = entry.data.decode("ascii")\n            except UnicodeDecodeError as exc:\n                raise BuildError("Non-ASCII link target") from exc\n            if not target or "\\0" in target or "\\n" in target or "\\\\" in target:\n                raise BuildError("Invalid link target")\n            if target.startswith("/"):\n                resolved = []\n            pending = target.split("/") + pending\n        else:\n            if entry and pending and not stat.S_ISDIR(entry.mode):\n                raise BuildError("Archive path traverses a non-directory")\n            resolved.append(component)\n    result = "/".join(resolved)\n    if result not in entries and not allow_missing:\n        raise BuildError("Missing link target or dependency: " + name)\n    return result\n\n\ndef normalize_generated(entries):\n    """Remove unnecessary host loader input, normalize account metadata."""\n    result = dict(entries)\n    for name in list(result):\n        entry = result[name]\n        if entry.mode & (stat.S_ISUID | stat.S_ISGID):\n            if not reviewed_generated_setuid_mount(name, entry.mode, entry.data):\n                raise BuildError("Unexpected privileged generated member: " + name)\n            result[name] = replace(entry, mode=entry.mode & ~stat.S_ISUID)\n        if name == "etc/ld.so.conf" or name.startswith("etc/ld.so.conf.d/"):\n            del result[name]\n    if "etc/passwd" in result:\n        result["etc/passwd"] = replace(result["etc/passwd"], data=b"root:*:0:0::/root:/bin/sh\\nnobody:*:65534:65534::/:/sbin/nologin\\n")\n    if "etc/group" in result:\n        clean = []\n        for line in result["etc/group"].data.decode("ascii").splitlines():\n            fields = line.split(":")\n            if len(fields) != 4 or not re.fullmatch(r"[a-z_][a-z0-9_-]*", fields[0]) or not fields[2].isdigit():\n                raise BuildError("Unexpected generated group record")\n            clean.append(f"{fields[0]}:*:{fields[2]}:")\n        result["etc/group"] = replace(result["etc/group"], data=("\\n".join(clean) + "\\n").encode())\n    if EMERGENCY_POLICY in result:\n        raise BuildError("Unexpected pre-existing shutdown policy")\n    result[EMERGENCY_POLICY] = Entry(EMERGENCY_POLICY, stat.S_IFREG | 0o600, EMERGENCY_CONTENT)\n    if "log" in result and (not stat.S_ISDIR(result["log"].mode) or result["log"].data):\n        raise BuildError("Unexpected existing log entry")\n    result["log"] = Entry("log", stat.S_IFDIR | 0o700)\n    # Absolute links would escape the staging directory before chroot. Resolve\n    # them in the archive\'s namespace, then retain only relative links.\n    for name, entry in list(result.items()):\n        if stat.S_ISLNK(entry.mode):\n            target = resolve_entry(result, name, allow_missing=True)\n            relative = posixpath.relpath(target, posixpath.dirname(name) or ".")\n            result[name] = replace(entry, data=relative.encode("ascii"))\n    return result\n\n\ndef validate_standard_systemd_config(entries):\n    entry = entries.get(SYSTEMD_CONFIG)\n    if entry is None:\n        return\n    if not stat.S_ISREG(entry.mode):\n        raise BuildError("Generated systemd.conf must be a regular file")\n    util_dir = SYSTEMD_CONFIGURATIONS.get(entry.data)\n    if util_dir is None:\n        raise BuildError("Generated systemd.conf differs from the four reviewed directory assignments")\n    daemon = entries[resolve_entry(entries, util_dir + "/systemd-udevd")]\n    if (not stat.S_ISREG(daemon.mode) or not daemon.mode & 0o111\n            or not daemon.data.startswith(b"\\x7fELF")):\n        raise BuildError("Generated systemd.conf does not point to the included systemd-udevd ELF")\n\n\ndef validate_paths(entries):\n    validate_standard_systemd_config(entries)\n    allowed_roots = {"bin", "sbin", "lib", "lib64", "usr", "etc", "var", "run", "dev", "proc", "sys", "sysroot", "root", "tmp", "oldroot", "oldsys", "log"}\n    etc_files = {"etc/passwd", "etc/group", "etc/mtab", "etc/os-release", "etc/initrd-release", "etc/ld.so.cache", "etc/fstab", METADATA, CHECKSUMS, EMERGENCY_POLICY, SYSTEMD_CONFIG}\n    forbidden_parts = {"luks", "secret.key", "header.img", "crypttab", "shadow", "gshadow", "machine-id", "ssh", "gnupg", ".ssh", ".gnupg"}\n    for name, entry in entries.items():\n        kind = stat.S_IFMT(entry.mode)\n        if entry.mode & (stat.S_ISUID | stat.S_ISGID):\n            raise BuildError("Privileged mode bits in final payload: " + name)\n        if name == ".":\n            if kind != stat.S_IFDIR:\n                raise BuildError("Archive root is not a directory")\n            continue\n        parts = name.split("/")\n        if set(parts) & forbidden_parts or parts[0] == "home" or (parts[0] == "root" and len(parts) > 1):\n            raise BuildError("Forbidden sensitive pathname: " + name)\n        if parts[0] not in allowed_roots and name not in ("init", "shutdown"):\n            raise BuildError("Unexpected top-level archive member: " + name)\n        if kind == stat.S_IFCHR:\n            if CHAR_DEVICES.get(name) != (entry.rdevmajor, entry.rdevminor):\n                raise BuildError("Unexpected device node")\n        elif entry.rdevmajor or entry.rdevminor:\n            raise BuildError("Unexpected device numbers")\n        if kind in (stat.S_IFREG, stat.S_IFLNK):\n            if parts[0] in {"dev", "run", "proc", "sys", "sysroot", "oldroot", "oldsys", "tmp", "root", "log"}:\n                raise BuildError("Runtime or user data in payload: " + name)\n            if parts[0] == "etc" and name not in etc_files and not name.startswith("etc/udev/rules.d/"):\n                raise BuildError("Unexpected host configuration: " + name)\n            if parts[0] == "var" and not (name.startswith("var/lib/dracut/") or name in ("var/run", "var/lock", "var/log")):\n                raise BuildError("Unexpected state in payload: " + name)\n        if kind == stat.S_IFREG:\n            if entry.data.startswith((b"LUKS\\xba\\xbe", b"SKUL\\xba\\xbe")):\n                raise BuildError("LUKS header material in payload")\n            if name == "etc/fstab" and entry.data.strip():\n                raise BuildError("Nonempty fstab in clean payload")\n            if name == EMERGENCY_POLICY and entry.data != EMERGENCY_CONTENT:\n                raise BuildError("Shutdown emergency policy differs from reviewed content")\n            if entry.mode & 0o022:\n                raise BuildError("Writable-by-others payload file")\n        if kind == stat.S_IFLNK:\n            if entry.data.startswith(b"/"):\n                raise BuildError("Absolute link remains in payload")\n            target = resolve_entry(entries, name, allow_missing=True)\n            if name == "etc/mtab" and target == "proc/self/mounts":\n                continue\n            if name in ("var/run", "var/lock") and target in ("run", "run/lock"):\n                continue\n            if name == "var/log" and target == "run/log":\n                continue\n            if target not in entries:\n                raise BuildError("Dangling archive symlink: " + name)\n        # A member beneath an archive symlink can overwrite a different member\n        # during extraction; dracut\'s find output must already be canonical.\n        parent = str(PurePosixPath(name).parent)\n        if parent != "." and resolve_entry(entries, parent, allow_missing=True) != parent:\n            raise BuildError("Archive member is stored below a symlink: " + name)\n\n\ndef elf_dependencies(data, *, shared_object=False):\n    """Read x86_64 ELF interpreter/DT_NEEDED; never execute a copied binary."""\n    if not data.startswith(b"\\x7fELF"):\n        if shared_object:\n            raise BuildError("ELF dependency is not an ELF shared object")\n        return None, [], []\n    if len(data) < 64 or data[4:6] != b"\\x02\\x01" or struct.unpack_from("<H", data, 18)[0] != 62:\n        raise BuildError("Unsupported or malformed ELF in payload")\n    if shared_object and struct.unpack_from("<H", data, 16)[0] != 3:  # ET_DYN\n        raise BuildError("ELF dependency is not a shared object")\n    phoff = struct.unpack_from("<Q", data, 32)[0]\n    phentsize, phnum = struct.unpack_from("<HH", data, 54)\n    if phentsize != 56 or phnum > 128 or phoff + phnum * phentsize > len(data):\n        raise BuildError("Invalid ELF program headers")\n    loads, dynamic, dynamic_mapping, interp = [], None, None, None\n    for i in range(phnum):\n        kind, _, offset, vaddr, _, size, memsize, _ = struct.unpack_from("<IIQQQQQQ", data, phoff + i * 56)\n        if offset + size > len(data):\n            raise BuildError("Truncated ELF segment")\n        if kind == 1:\n            if shared_object and size > memsize:\n                raise BuildError("ELF shared object has an invalid loadable segment")\n            loads.append((vaddr, size, offset))\n        elif kind == 2:\n            if shared_object and dynamic is not None:\n                raise BuildError("ELF shared object has multiple dynamic segments")\n            dynamic = data[offset:offset + size]\n            dynamic_mapping = vaddr, size, offset\n        elif kind == 3:\n            interp = data[offset:offset + size].rstrip(b"\\0").decode("ascii")\n    if shared_object:\n        if not any(size for _, size, _ in loads) or not dynamic:\n            raise BuildError("ELF shared object lacks loadable or dynamic metadata")\n        dynaddr, dynsize, dynoffset = dynamic_mapping\n        if not any(vaddr <= dynaddr and dynaddr + dynsize <= vaddr + size\n                   and dynoffset == offset + dynaddr - vaddr\n                   for vaddr, size, offset in loads):\n            raise BuildError("ELF shared object\'s dynamic metadata is not loadable")\n    needed, search_offsets, straddr, strsize = [], [], None, None\n    terminated = False\n    if dynamic:\n        if len(dynamic) % 16:\n            raise BuildError("Invalid ELF dynamic section")\n        for offset in range(0, len(dynamic), 16):\n            tag, value = struct.unpack_from("<qQ", dynamic, offset)\n            if tag == 0:\n                terminated = True\n                break\n            if shared_object and tag == 0x6FFFFFFB and value & 0x08000000:  # DT_FLAGS_1 / DF_1_PIE\n                raise BuildError("ELF dependency is a PIE executable")\n            if tag == 1:\n                needed.append(value)\n            elif tag == 5:\n                straddr = value\n            elif tag == 10:\n                strsize = value\n            elif tag in (15, 29):\n                search_offsets.append(value)\n    if shared_object and not terminated:\n        raise BuildError("ELF shared object\'s dynamic metadata lacks DT_NULL")\n    if not needed and not search_offsets:\n        return interp, [], []\n    strings = None\n    if straddr is not None and strsize is not None:\n        for vaddr, size, offset in loads:\n            if vaddr <= straddr and straddr + strsize <= vaddr + size:\n                strings = data[offset + straddr - vaddr:offset + straddr - vaddr + strsize]\n                break\n    if strings is None:\n        raise BuildError("ELF dependency string table is absent")\n    def string_at(offset):\n        end = strings.find(b"\\0", offset)\n        if end < 0:\n            raise BuildError("Unterminated ELF dependency")\n        return strings[offset:end].decode("ascii")\n    names = []\n    for offset in needed:\n        name = string_at(offset)\n        if not SAFE_NAME.fullmatch(name):\n            raise BuildError("Unsupported ELF dependency path")\n        names.append(name)\n    search_paths = [part for offset in search_offsets for part in string_at(offset).split(":")]\n    return interp, names, search_paths\n\n\ndef validate_payload(entries):\n    validate_paths(entries)\n    policy = entries.get(EMERGENCY_POLICY)\n    if policy is None:\n        raise BuildError("Shutdown emergency policy absent")\n    if not stat.S_ISREG(policy.mode) or policy.data != EMERGENCY_CONTENT:\n        raise BuildError("Shutdown emergency policy must be a regular file with reviewed content")\n    for name in REQUIRED:\n        target = entries[resolve_entry(entries, name)]\n        if not stat.S_ISREG(target.mode) or not target.mode & 0o111 or not target.data:\n            raise BuildError("Required executable absent: " + name)\n    for name in ("lib/dracut-lib.sh", "lib/dracut-dev-lib.sh", "lib/dracut/modules.txt", "var/lib/dracut/hooks/shutdown/25-dm-shutdown.sh"):\n        target = entries[resolve_entry(entries, name)]\n        if not stat.S_ISREG(target.mode) or not target.data:\n            raise BuildError("Required dracut component absent: " + name)\n    modentry = entries[resolve_entry(entries, "lib/dracut/modules.txt")]\n    if set(modentry.data.decode("ascii").split()) != MODULES:\n        raise BuildError("Unexpected dracut module set")\n    for entry in entries.values():\n        if not stat.S_ISREG(entry.mode):\n            continue\n        interp, needed, search_paths = elf_dependencies(entry.data)\n        if interp:\n            dependency = entries[resolve_entry(entries, interp)]\n            if not stat.S_ISREG(dependency.mode):\n                raise BuildError("ELF loader is not a regular file")\n        for soname in needed:\n            library_paths = []\n            for path in search_paths:\n                origin = "/" + str(PurePosixPath(entry.name).parent)\n                expanded = path.replace("${ORIGIN}", origin).replace("$ORIGIN", origin)\n                if not expanded.startswith("/") or "$" in expanded or not expanded:\n                    raise BuildError("Unsupported dynamic-library search path")\n                library_paths.append(expanded)\n            library_paths.extend(("/usr/lib64", "/lib64", "/usr/lib", "/lib"))\n            found = False\n            for directory in library_paths:\n                candidate = resolve_entry(entries, directory + "/" + soname, allow_missing=True)\n                if candidate in entries and stat.S_ISREG(entries[candidate].mode):\n                    library = entries[candidate]\n                    # Reuse the same architecture/header checks even when the\n                    # dependency precedes its own iteration through entries.\n                    elf_dependencies(library.data, shared_object=True)\n                    found = True\n                    break\n            if not found:\n                raise BuildError("ELF dependency missing from standard paths: " + soname)\n\n\ndef verify_installed_bytes(entries, source_hashes):\n    """Ensure standard shutdown scripts and copied ELF bytes were not patched."""\n    scripts = {\n        "shutdown": "/usr/lib/dracut/modules.d/99shutdown/shutdown.sh",\n        "lib/dracut-lib.sh": "/usr/lib/dracut/modules.d/99base/dracut-lib.sh",\n        "lib/dracut-dev-lib.sh": "/usr/lib/dracut/modules.d/99base/dracut-dev-lib.sh",\n        "var/lib/dracut/hooks/shutdown/25-dm-shutdown.sh": "/usr/lib/dracut/modules.d/90dm/dm-shutdown.sh",\n    }\n    for destination, source in scripts.items():\n        entry = entries[resolve_entry(entries, destination)]\n        if digest(entry.data) != source_hashes[source]:\n            raise BuildError("Standard shutdown component differs from installed source")\n    copied = {}\n    for entry in entries.values():\n        if not stat.S_ISREG(entry.mode) or not entry.data.startswith(b"\\x7fELF"):\n            continue\n        source = Path("/" + entry.name)\n        if entry.name == "usr/bin/dracut-util":\n            source = Path("/usr/lib/dracut/dracut-util")\n        info = source.stat()\n        if info.st_uid != 0 or info.st_mode & 0o022 or not stat.S_ISREG(info.st_mode):\n            raise BuildError("Untrusted copied executable source")\n        expected = digest(source.read_bytes())\n        if digest(entry.data) != expected:\n            raise BuildError("Copied executable differs from installed source: " + entry.name)\n        copied[str(source)] = expected\n    return copied\n\n\ndef clean_env(work):\n    return {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C", "LANG": "C", "HOME": "/", "TMPDIR": str(work)}\n\n\ndef command(argv, env, timeout=30):\n    result = subprocess.run(argv, env=env, cwd="/", stdin=subprocess.DEVNULL,\n                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False)\n    if result.returncode:\n        raise BuildError("Required command failed: " + argv[0])\n    return result.stdout.decode("utf-8", errors="strict").strip()\n\n\ndef check_workdir(work, mountinfo=None):\n    if not work.is_absolute() or work.resolve() != work or not any(work == root or root in work.parents for root in ALLOWED_RAM_ROOTS):\n        raise BuildError("Work directory must be inside the designated /run RAM area")\n    for parent in (work, *work.parents):\n        info = parent.lstat()\n        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:\n            raise BuildError("Work directory ancestry must be root-owned and non-writable by others")\n    rows = (Path("/proc/self/mountinfo").read_text() if mountinfo is None else mountinfo).splitlines()\n    best = None\n    for row in rows:\n        before, after = row.split(" - ", 1)\n        left, right = before.split(), after.split()\n        point = Path(re.sub(r"\\\\([0-7]{3})", lambda m: chr(int(m[1], 8)), left[4]))\n        if point == work or point in work.parents:\n            if best is None or len(str(point)) > len(str(best[0])):\n                best = point, right[0], set(left[5].split(",")) | set(right[2].split(","))\n    if best is None or best[1] != "tmpfs" or "noswap" not in best[2] or "rw" not in best[2]:\n        raise BuildError("Work directory is not on writable tmpfs with noswap")\n\n\ndef dracut_argv(work, raw, kernel, providers):\n    return ["/usr/bin/dracut", "--conf", "/dev/null", "--confdir", str(work / "conf"),\n            "--modules", "base shutdown dm", "--no-hostonly", "--no-hostonly-cmdline",\n            "--no-hostonly-default-device", "--no-kernel", "--no-early-microcode",\n            "--nomdadmconf", "--nolvmconf", "--nofscks", "--no-uefi", "--no-compress",\n            "--nostrip", "--nohardlink", "--noprefix", "--tmpdir", str(work / "tmp"),\n            "--logfile", str(work / "dracut.log"), "--install",\n            EXTRA_TOOLS + " " + " ".join(providers), str(raw), kernel]\n\n\ndef build(args):\n    if os.geteuid() != 0:\n        raise BuildError("The real build requires root; importing and pure tests do not")\n    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))\n    os.umask(0o077)\n    work, output, manifest = map(Path, (args.work, args.output, args.manifest))\n    check_workdir(work)\n    if not re.fullmatch(r"[A-Za-z0-9_.+-]+", args.kernel):\n        raise BuildError("Invalid kernel version")\n    for destination in (output, manifest):\n        if destination.parent != work or not SAFE_NAME.fullmatch(destination.name) or destination.exists() or destination.is_symlink():\n            raise BuildError("Outputs must be new files directly inside the work directory")\n    if output == manifest:\n        raise BuildError("Archive and manifest must be separate")\n    env = clean_env(work)\n    version = command(["/usr/bin/dracut", "--version"], env)\n    if not re.fullmatch(r"dracut 103(?:[-.][A-Za-z0-9_.+-]+)?", version):\n        raise BuildError("This builder has only been reviewed for dracut 103")\n    if command(["/usr/sbin/getenforce"], env) != "Disabled":\n        raise BuildError("This initial payload version requires SELinux Disabled")\n    fips = Path("/proc/sys/crypto/fips_enabled")\n    if fips.exists() and fips.read_text().strip() != "0":\n        raise BuildError("FIPS operating mode has not been reviewed for this payload")\n    stage = work / "builder"\n    stage.mkdir(mode=0o700)\n    (stage / "conf").mkdir(mode=0o700)\n    (stage / "tmp").mkdir(mode=0o700)\n    vendor = Path("/usr/lib/dracut/dracut.conf.d")\n    vendor_names = sorted(p.name for p in vendor.glob("*.conf"))\n    for name in vendor_names:\n        if not SAFE_NAME.fullmatch(name):\n            raise BuildError("Unsupported vendor configuration filename")\n        (stage / "conf" / name).write_bytes(b"")\n    providers = sorted({str(p.resolve()) for base in (Path("/usr/lib64"), Path("/lib64"))\n                        for sub in ("", "tls/", "x86_64/", "tls/x86_64/")\n                        for name in ("legacy.so", "fips.so")\n                        if (p := base / sub / "ossl-modules" / name).is_file()})\n    if not any(Path(p).name == "legacy.so" for p in providers):\n        raise BuildError("OpenSSL legacy provider not found in reviewed library paths")\n    source_hashes = {}\n    for source in (*SOURCE_FILES, *providers):\n        path = Path(source)\n        info = path.stat()\n        if info.st_uid != 0 or info.st_mode & 0o022 or not stat.S_ISREG(info.st_mode):\n            raise BuildError("Untrusted source permissions: " + source)\n        source_hashes[source] = digest(path.read_bytes())\n    packages = command(["/usr/bin/rpm", "-q", "dracut", "systemd", "cryptsetup", "openssl-libs", "device-mapper"], env).splitlines()\n    raw = stage / "raw.cpio"\n    argv = dracut_argv(stage, raw, args.kernel, providers)\n    # No inherited initdir/dracut variables: the outer image may contain secrets.\n    command(argv, clean_env(stage / "tmp"), timeout=300)\n    if vendor_names != sorted(p.name for p in vendor.glob("*.conf")):\n        raise BuildError("Vendor configuration set changed during construction")\n    for source, expected in source_hashes.items():\n        if digest(Path(source).read_bytes()) != expected:\n            raise BuildError("Source changed during construction")\n    if raw.stat().st_size > MAX_BYTES:\n        raise BuildError("Payload exceeds size limit")\n    generated = parse_newc(raw.read_bytes(), allow_generated_setuid=True)\n    normalized_permissions = [\n        {"path": name, "from": "4755", "to": "0755", "content_sha256": digest(entry.data)}\n        for name, entry in sorted(generated.items()) if entry.mode & stat.S_ISUID\n    ]\n    entries = normalize_generated(generated)\n    validate_payload(entries)\n    copied_hashes = verify_installed_bytes(entries, source_hashes)\n    metadata = {"schema": 1, "purpose": "standard-dracut-shutdown-tools-only",\n                "kernel": args.kernel, "dracut": version, "packages": packages,\n                "modules": sorted(MODULES), "source_sha256": source_hashes,\n                "copied_elf_sha256": copied_hashes,\n                "normalized_permissions": normalized_permissions,\n                "standard_systemd_conf_sha256": digest(entries[SYSTEMD_CONFIG].data) if SYSTEMD_CONFIG in entries else None,\n                "providers": providers, "selinux": "Disabled",\n                "proof_limit": "Build and static verification only; no shutdown or memory-wipe proof"}\n    entries["etc/v56-exitrd"] = Entry("etc/v56-exitrd", stat.S_IFDIR | 0o700)\n    entries[METADATA] = Entry(METADATA, stat.S_IFREG | 0o600, (json.dumps(metadata, sort_keys=True, indent=2) + "\\n").encode())\n    checksums = "".join(f"{digest(e.data)}  {e.name}\\n" for e in sorted(entries.values(), key=lambda e: e.name) if stat.S_ISREG(e.mode))\n    entries[CHECKSUMS] = Entry(CHECKSUMS, stat.S_IFREG | 0o600, checksums.encode())\n    archive = pack_newc(entries)\n    validate_payload(parse_newc(archive))\n    metadata["archive_sha256"] = digest(archive)\n    metadata["archive_bytes"] = len(archive)\n    metadata["regular_files"] = sum(stat.S_ISREG(e.mode) for e in entries.values())\n    metadata["checksums_path"] = CHECKSUMS\n    metadata["symlinks"] = {n: e.data.decode("ascii") for n, e in entries.items() if stat.S_ISLNK(e.mode)}\n    # Publication is exclusive. The caller only accepts the pair after exit 0.\n    with output.open("xb") as stream:\n        stream.write(archive)\n    with manifest.open("x", encoding="utf-8") as stream:\n        json.dump(metadata, stream, sort_keys=True, indent=2)\n        stream.write("\\n")\n    print("PAYLOAD_STRUMENTI_VERIFICATO " + metadata["archive_sha256"])\n\n\ndef main():\n    parser = argparse.ArgumentParser(description=__doc__)\n    sub = parser.add_subparsers(dest="action", required=True)\n    build_parser = sub.add_parser("build")\n    for option in ("work", "output", "manifest", "kernel"):\n        build_parser.add_argument("--" + option, required=True)\n    args = parser.parse_args()\n    try:\n        build(args)\n    except (BuildError, OSError, ValueError, UnicodeError, subprocess.SubprocessError) as exc:\n        print("PAYLOAD_NON_CREATO: " + str(exc), file=sys.stderr)\n        return 1\n    return 0\n\n\nif __name__ == "__main__":\n    raise SystemExit(main())\n', 'candidate-verify.py': '#!/usr/bin/python3\n"""Read-only verification of the exitrd inside one datashur-maint candidate.\n\nRun with /usr/bin/python3 -I. Never unpack the outer initramfs: it contains the\ndetached LUKS header. Each lsinitrd invocation selects exactly ONE public member\nand streams it to memory (dracut 103 otherwise caches the entire decompressed\nimage). lsinitrd\'s temporary directory remains in the existing noswap tmpfs.\nNo shutdown program, copied executable, volume operation or image build runs.\n"""\n\nimport argparse\nfrom contextlib import contextmanager\nimport hashlib\nimport json\nimport os\nfrom pathlib import Path\nimport re\nimport resource\nimport selectors\nimport signal\nimport stat\nimport subprocess\nimport sys\nimport time\nimport types\n\n\nRAM = Path(\'/run/datashur-maint\')\nBUILDER = Path(\'/usr/local/lib/v56-exitrd/payload-builder.py\')\nMODULE = Path(\'/usr/lib/dracut/modules.d/98v56-exitrd\')\nLSINITRD = Path(\'/usr/bin/lsinitrd\')\nPAYLOAD = \'usr/lib/v56-exitrd/payload.cpio\'\nMANIFEST = \'usr/lib/v56-exitrd/metadata.json\'\nPAYLOAD_SUM = \'usr/lib/v56-exitrd/payload.sha256\'\n# dracut-ng/103/dracut-init.sh inst_hook writes /var/lib, not /usr/lib.\nHOOK = \'var/lib/dracut/hooks/pre-pivot/98-stage-exitrd.sh\'\nMODULE_LIST = \'usr/lib/dracut/modules.txt\'\nMAX_IMAGE = 1024 * 1024 * 1024\nMAX_MEMBER = 128 * 1024 * 1024\nMEMBERS = {PAYLOAD: MAX_MEMBER, MANIFEST: 2 * 1024 * 1024,\n           PAYLOAD_SUM: 256, HOOK: 128 * 1024, MODULE_LIST: 64 * 1024}\nEXTERNAL_FIELDS = {\'archive_sha256\', \'archive_bytes\', \'regular_files\',\n                   \'checksums_path\', \'symlinks\'}\nINTERNAL_FIELDS = {\'schema\', \'purpose\', \'kernel\', \'dracut\', \'packages\', \'modules\',\n                   \'source_sha256\', \'copied_elf_sha256\', \'normalized_permissions\',\n                   \'standard_systemd_conf_sha256\', \'providers\', \'selinux\', \'proof_limit\'}\nHEX = re.compile(r\'[0-9a-f]{64}\\Z\')\n\n\nclass VerifyError(Exception):\n    """Only fixed diagnostics are exposed; never include candidate contents."""\n\n\ndef sha256(data):\n    return hashlib.sha256(data).hexdigest()\n\n\ndef identity(info):\n    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns,\n            info.st_ctime_ns, info.st_mode, info.st_uid, info.st_gid, info.st_nlink)\n\n\ndef trusted_file(path, limit=MAX_MEMBER, *, no_symlink=False):\n    """Read root-controlled system bytes, checking both link and target ancestry."""\n    path = Path(path)\n    if not path.is_absolute() or \'..\' in path.parts:\n        raise VerifyError(\'Invalid installed source path\')\n    resolved = path.resolve(strict=True)\n    for candidate in set((path, resolved, *path.parents, *resolved.parents)):\n        info = candidate.lstat()\n        if info.st_uid != 0:\n            raise VerifyError(\'Installed source is not controlled by root\')\n        if stat.S_ISLNK(info.st_mode):\n            if no_symlink or candidate == resolved:\n                raise VerifyError(\'Symlink in protected installation path\')\n        elif info.st_mode & 0o022:\n            raise VerifyError(\'Installed source is writable by others\')\n        if candidate not in (path, resolved) and not (stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)):\n            raise VerifyError(\'Invalid installed source ancestry\')\n    with resolved.open(\'rb\') as stream:\n        before = os.fstat(stream.fileno())\n        if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= limit:\n            raise VerifyError(\'Invalid installed source type or size\')\n        data = stream.read(limit + 1)\n        if len(data) > limit or identity(before) != identity(os.fstat(stream.fileno())):\n            raise VerifyError(\'Installed source changed while reading\')\n    if identity(before) != identity(resolved.stat()) or path.resolve(strict=True) != resolved:\n        raise VerifyError(\'Installed source was replaced while reading\')\n    return data\n\n\ndef mount_at(path, mountinfo):\n    found = None\n    for line in mountinfo.splitlines():\n        left, right = line.split(\' - \', 1)\n        left, right = left.split(), right.split()\n        point = Path(re.sub(r\'\\\\([0-7]{3})\', lambda m: chr(int(m[1], 8)), left[4]))\n        if point == path or point in path.parents:\n            if found is None or len(str(point)) >= len(str(found[0])):\n                found = point, right[0], set(left[5].split(\',\')) | set(right[2].split(\',\'))\n    return found\n\n\ndef guard_candidate(image, kernel, mountinfo=None):\n    if os.geteuid() != 0:\n        raise VerifyError(\'Candidate verification requires root\')\n    if not re.fullmatch(r\'[A-Za-z0-9_.+-]+\', kernel):\n        raise VerifyError(\'Invalid kernel version\')\n    if image != RAM / (\'prova-\' + kernel + \'.img\') or not image.is_absolute():\n        raise VerifyError(\'Only the named datashur-maint RAM candidate is accepted\')\n    for directory in (RAM / \'tmp\', RAM, *RAM.parents):\n        info = directory.lstat()\n        if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:\n            raise VerifyError(\'Untrusted RAM directory ancestry\')\n        if directory in (RAM, RAM / \'tmp\') and stat.S_IMODE(info.st_mode) != 0o700:\n            raise VerifyError(\'Maintenance RAM directories must have mode 0700\')\n    rows = Path(\'/proc/self/mountinfo\').read_text() if mountinfo is None else mountinfo\n    for directory in (RAM, RAM / \'tmp\', image):\n        mount = mount_at(directory, rows)\n        if not mount or mount[0] != RAM or mount[1] != \'tmpfs\' or not {\'rw\', \'noswap\'} <= mount[2]:\n            raise VerifyError(\'Candidate and temporary directory must share dedicated noswap tmpfs\')\n    info = image.lstat()\n    if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o077\n            or info.st_nlink != 1 or not 0 < info.st_size <= MAX_IMAGE):\n        raise VerifyError(\'Candidate must be one private root-owned regular file\')\n    return info\n\n\ndef hash_fd(fd):\n    value, offset = hashlib.sha256(), 0\n    while True:\n        block = os.pread(fd, 1024 * 1024, offset)\n        if not block:\n            return value.hexdigest()\n        offset += len(block)\n        if offset > MAX_IMAGE:\n            raise VerifyError(\'Candidate grew beyond its size limit\')\n        value.update(block)\n\n\n@contextmanager\ndef deferred_spawn_signals():\n    """Keep handled signals pending until the caller owns the child handle.\n\n    These CLI programs spawn on the main thread. Temporary Python handlers do\n    not block signals in the child: exec resets caught handlers to defaults.\n    Ignored/default dispositions are left unchanged, and no preexec_fn is used.\n    """\n    saved, pending = {}, []\n    def defer(signum, frame):\n        pending.append((signum, frame))\n    try:\n        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):\n            handler = signal.getsignal(signum)\n            if callable(handler):\n                saved[signum] = handler\n                signal.signal(signum, defer)\n        yield\n    finally:\n        # Spawn has finished. Block only while restoring every handler so an\n        # arriving signal cannot interrupt restoration halfway through. This\n        # mask is never active during Popen and is not inherited by its child.\n        previous_mask = signal.pthread_sigmask(signal.SIG_BLOCK, saved)\n        try:\n            for signum, handler in saved.items():\n                signal.signal(signum, handler)\n        finally:\n            signal.pthread_sigmask(signal.SIG_SETMASK, previous_mask)\n        for signum, frame in pending:\n            saved[signum](signum, frame)\n\n\ndef bounded_command(argv, limit, *, pass_fds=(), timeout=180):\n    """Bound stdout while reading; do not capture or expose command stderr."""\n    env = {\'PATH\': \'/usr/sbin:/usr/bin:/sbin:/bin\', \'LC_ALL\': \'C\',\n           \'LANG\': \'C\', \'HOME\': \'/\', \'TMPDIR\': str(RAM / \'tmp\')}\n    process, selector = None, None\n    completed = False\n    try:\n        with deferred_spawn_signals():\n            process = subprocess.Popen(argv, cwd=\'/\', env=env, stdin=subprocess.DEVNULL,\n                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,\n                                       pass_fds=pass_fds, start_new_session=True)\n        # Selector construction and registration can fail after the child starts.\n        # They therefore belong inside the same cleanup scope as the read loop.\n        selector = selectors.DefaultSelector()\n        selector.register(process.stdout, selectors.EVENT_READ)\n        output = bytearray()\n        deadline = time.monotonic() + timeout\n        while selector.get_map():\n            remaining = deadline - time.monotonic()\n            if remaining <= 0:\n                raise VerifyError(\'Member read timed out\')\n            for key, _ in selector.select(remaining):\n                block = os.read(key.fd, min(65536, limit + 1 - len(output)))\n                if not block:\n                    selector.unregister(key.fileobj)\n                else:\n                    output.extend(block)\n                    if len(output) > limit:\n                        raise VerifyError(\'Selected member exceeds its size limit\')\n        remaining = deadline - time.monotonic()\n        if remaining <= 0 or process.wait(timeout=remaining) != 0:\n            raise VerifyError(\'Selected member could not be read\')\n        completed = True\n        return bytes(output)\n    finally:\n        try:\n            # Terminate first: even selector.close failure must not skip cleanup.\n            if process is not None and not completed:\n                try:\n                    os.killpg(process.pid, signal.SIGKILL)\n                except ProcessLookupError:\n                    pass\n                try:\n                    process.wait(timeout=5)\n                except subprocess.TimeoutExpired:\n                    pass\n        finally:\n            try:\n                if selector is not None:\n                    selector.close()\n            finally:\n                if process is not None:\n                    process.stdout.close()\n\n\ndef extract_member(fd, name):\n    if name not in MEMBERS:\n        raise VerifyError(\'Member is outside the public exitrd allowlist\')\n    return bounded_command([str(LSINITRD), \'-f\', name, \'/proc/self/fd/\' + str(fd)],\n                           MEMBERS[name], pass_fds=(fd,))\n\n\ndef strict_json(data):\n    def unique(pairs):\n        result = {}\n        for key, value in pairs:\n            if key in result:\n                raise VerifyError(\'Duplicate metadata field\')\n            result[key] = value\n        return result\n    result = json.loads(data.decode(\'utf-8\'), object_pairs_hook=unique,\n                        parse_constant=lambda _: (_ for _ in ()).throw(VerifyError(\'Invalid metadata number\')))\n    if not isinstance(result, dict):\n        raise VerifyError(\'Metadata must be an object\')\n    return result\n\n\ndef current_providers():\n    return sorted({str(p.resolve(strict=True)) for base in (Path(\'/usr/lib64\'), Path(\'/lib64\'))\n                   for sub in (\'\', \'tls/\', \'x86_64/\', \'tls/x86_64/\')\n                   for name in (\'legacy.so\', \'fips.so\')\n                   if (p := base / sub / \'ossl-modules\' / name).is_file()})\n\n\ndef verify_payload(builder, payload, manifest_bytes, sum_bytes, kernel, source_reader=trusted_file):\n    """Validate public bytes in memory, then compare them with installed sources."""\n    digest = sha256(payload)\n    if sum_bytes != (digest + \'  payload.cpio\\n\').encode(\'ascii\'):\n        raise VerifyError(\'Outer payload checksum does not match\')\n    metadata = strict_json(manifest_bytes)\n    if set(metadata) != INTERNAL_FIELDS | EXTERNAL_FIELDS:\n        raise VerifyError(\'Unexpected metadata schema fields\')\n    if (type(metadata[\'schema\']) is not int or metadata[\'schema\'] != 1\n            or metadata[\'purpose\'] != \'standard-dracut-shutdown-tools-only\'\n            or metadata[\'kernel\'] != kernel or metadata[\'selinux\'] != \'Disabled\'\n            or metadata[\'modules\'] != sorted(builder.MODULES)\n            or not isinstance(metadata[\'dracut\'], str)\n            or not re.fullmatch(r\'dracut 103(?:[-.][A-Za-z0-9_.+-]+)?\', metadata[\'dracut\'])\n            or metadata[\'archive_sha256\'] != digest\n            or type(metadata[\'archive_bytes\']) is not int or metadata[\'archive_bytes\'] != len(payload)\n            or metadata[\'checksums_path\'] != builder.CHECKSUMS):\n        raise VerifyError(\'Payload metadata does not match the candidate\')\n    if not isinstance(metadata[\'packages\'], list) or not metadata[\'packages\'] or any(not isinstance(p, str) or not p for p in metadata[\'packages\']):\n        raise VerifyError(\'Invalid package metadata\')\n    entries = builder.parse_newc(payload)\n    builder.validate_payload(entries)\n    for name in (builder.METADATA, builder.CHECKSUMS):\n        if name not in entries or not stat.S_ISREG(entries[name].mode):\n            raise VerifyError(\'Payload integrity metadata must be regular files\')\n    inner = strict_json(entries[builder.METADATA].data)\n    if inner != {key: value for key, value in metadata.items() if key not in EXTERNAL_FIELDS}:\n        raise VerifyError(\'Internal and external metadata disagree\')\n    expected_checksums = \'\'.join(sha256(entry.data) + \'  \' + entry.name + \'\\n\'\n                                 for entry in sorted(entries.values(), key=lambda e: e.name)\n                                 if stat.S_ISREG(entry.mode) and entry.name != builder.CHECKSUMS).encode(\'ascii\')\n    if entries[builder.CHECKSUMS].data != expected_checksums:\n        raise VerifyError(\'Payload checksums are incomplete or do not match\')\n    if (type(metadata[\'regular_files\']) is not int\n            or metadata[\'regular_files\'] != sum(stat.S_ISREG(e.mode) for e in entries.values())\n            or metadata[\'symlinks\'] != {n: e.data.decode(\'ascii\') for n, e in entries.items() if stat.S_ISLNK(e.mode)}):\n        raise VerifyError(\'Payload inventory does not match metadata\')\n    config = entries.get(builder.SYSTEMD_CONFIG)\n    if metadata[\'standard_systemd_conf_sha256\'] != (sha256(config.data) if config else None):\n        raise VerifyError(\'Systemd configuration checksum does not match\')\n    for name in builder.REQUIRED:\n        if name != \'shutdown\' and not entries[builder.resolve_entry(entries, name)].data.startswith(b\'\\x7fELF\'):\n            raise VerifyError(\'A required tool is not an ELF executable\')\n    normalized = metadata[\'normalized_permissions\']\n    if not isinstance(normalized, list):\n        raise VerifyError(\'Invalid permission normalization metadata\')\n    seen = set()\n    for item in normalized:\n        if (not isinstance(item, dict) or set(item) != {\'path\', \'from\', \'to\', \'content_sha256\'}\n                or not isinstance(item[\'path\'], str) or item[\'path\'] in seen\n                or item[\'path\'] not in builder.GENERATED_SETUID_MOUNTS\n                or item[\'from\'] != \'4755\' or item[\'to\'] != \'0755\'\n                or item[\'content_sha256\'] != sha256(entries[item[\'path\']].data)\n                or stat.S_IMODE(entries[item[\'path\']].mode) != 0o755):\n            raise VerifyError(\'Permission normalization metadata does not match\')\n        seen.add(item[\'path\'])\n    providers = current_providers()\n    if metadata[\'providers\'] != providers or not any(Path(p).name == \'legacy.so\' for p in providers):\n        raise VerifyError(\'Installed OpenSSL providers differ from the build\')\n    expected_sources = set(builder.SOURCE_FILES) | set(providers)\n    hashes = metadata[\'source_sha256\']\n    if not isinstance(hashes, dict) or set(hashes) != expected_sources:\n        raise VerifyError(\'Installed source inventory differs from the build\')\n    for source, expected in hashes.items():\n        if not isinstance(expected, str) or not HEX.fullmatch(expected) or sha256(source_reader(source)) != expected:\n            raise VerifyError(\'Installed source checksum differs from the build\')\n    # The installed builder compares the four stock scripts and every ELF byte\n    # with current host files; it never runs any copied program.\n    copied = builder.verify_installed_bytes(entries, hashes)\n    if not isinstance(metadata[\'copied_elf_sha256\'], dict) or copied != metadata[\'copied_elf_sha256\']:\n        raise VerifyError(\'Copied ELF inventory differs from installed sources\')\n    for source, expected in copied.items():\n        if sha256(source_reader(source)) != expected:\n            raise VerifyError(\'Installed ELF changed during verification\')\n    return digest, len(entries)\n\n\ndef load_builder(source):\n    module = types.ModuleType(\'_v56_installed_payload_builder\')\n    module.__file__ = str(BUILDER)\n    sys.modules[module.__name__] = module\n    exec(compile(source, str(BUILDER), \'exec\'), module.__dict__)\n    return module\n\n\ndef verify_candidate(image, kernel):\n    initial = guard_candidate(image, kernel)\n    trusted = {path: trusted_file(path, no_symlink=True) for path in\n               (BUILDER, MODULE / \'module-setup.sh\', MODULE / \'stage-exitrd.sh\', LSINITRD)}\n    builder = load_builder(trusted[BUILDER])\n    fd = os.open(image, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)\n    try:\n        if identity(initial) != identity(os.fstat(fd)):\n            raise VerifyError(\'Candidate was replaced before reading\')\n        if os.pread(fd, 2, 0) == b\'MZ\':\n            raise VerifyError(\'UEFI containers are not supported\')\n        before = hash_fd(fd)\n        public = {name: extract_member(fd, name) for name in MEMBERS}\n        if public[HOOK] != trusted[MODULE / \'stage-exitrd.sh\']:\n            raise VerifyError(\'Embedded boot hook differs from the installed hook\')\n        modules = public[MODULE_LIST].decode(\'ascii\').splitlines()\n        if (not modules or len(modules) != len(set(modules))\n                or any(not re.fullmatch(r\'[A-Za-z0-9_.+-]+\', name) for name in modules)\n                or not {\'v56-exitrd\', \'datashur-maint\'} <= set(modules)):\n            raise VerifyError(\'Required outer dracut modules are absent or malformed\')\n        payload_hash, count = verify_payload(builder, public[PAYLOAD], public[MANIFEST], public[PAYLOAD_SUM], kernel)\n        after = hash_fd(fd)\n        final = guard_candidate(image, kernel)\n        if before != after or identity(initial) != identity(final) or identity(initial) != identity(os.fstat(fd)):\n            raise VerifyError(\'Candidate changed during verification\')\n        for path, content in trusted.items():\n            if trusted_file(path, no_symlink=True) != content:\n                raise VerifyError(\'Verifier installation changed during verification\')\n        return {\'schema\': 1, \'status\': \'verified\', \'kernel\': kernel,\n                \'image_sha256\': before, \'payload_sha256\': payload_hash,\n                \'payload_entries\': count, \'verification\': \'static-only\'}\n    finally:\n        os.close(fd)\n\n\ndef main(argv=None):\n    parser = argparse.ArgumentParser(description=__doc__)\n    parser.add_argument(\'--image\', required=True)\n    parser.add_argument(\'--kernel\', required=True)\n    args = parser.parse_args(argv)\n    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))\n    os.umask(0o077)\n    sys.dont_write_bytecode = True\n    def interrupted(signum, frame):\n        raise VerifyError(\'Candidate verification interrupted\')\n    old_handlers = {sig: signal.signal(sig, interrupted)\n                    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}\n    try:\n        result = verify_candidate(Path(args.image), args.kernel)\n    except VerifyError as exc:\n        print(json.dumps({\'status\': \'failed\', \'reason\': str(exc)}, sort_keys=True), file=sys.stderr)\n        return 1\n    except Exception:\n        # Builder and parser exceptions can contain archive-controlled names.\n        # Keep the public failure message fixed rather than leaking such bytes.\n        print(\'{"status":"failed","reason":"candidate exitrd verification failed"}\', file=sys.stderr)\n        return 1\n    finally:\n        for sig, handler in old_handlers.items():\n            signal.signal(sig, handler)\n    print(json.dumps(result, sort_keys=True, separators=(\',\', \':\')))\n    return 0\n\n\nif __name__ == \'__main__\':\n    raise SystemExit(main())\n', 'header-verify.sh': '#!/bin/bash\n# Exact existing datashur-maint verification function; no automatic invocation.\nverify_image() {\n    local ds_k=$1 ds_image="$DS_RAM/prova-$1.img"\n    ds_fresh_header\n    [[ -f $ds_image && ! -L $ds_image ]] || { ds_error \'Candidata in RAM assente.\'; return 1; }\n    export TMPDIR="$DS_RAM/tmp"\n    lsinitrd -f luks/header.img "$ds_image" > "$DS_RAM/header-verifica.img"\n    cmp -s "$DS_RAM/header.img" "$DS_RAM/header-verifica.img" || {\n        ds_error \'Header nella candidata diverso dall originale.\'; return 1;\n    }\n    lsinitrd -f etc/crypttab "$ds_image" > "$DS_RAM/crypttab-verifica"\n    ds_image_crypttab > "$DS_RAM/crypttab-attesa"\n    cmp -s "$DS_RAM/crypttab-attesa" "$DS_RAM/crypttab-verifica" || {\n        ds_error \'crypttab della candidata non corretta.\'; return 1;\n    }\n    lsinitrd -m "$ds_image" > "$DS_RAM/moduli-verifica"\n    local ds_module\n    for ds_module in crypt systemd-cryptsetup i18n qubes-pciback datashur-maint; do\n        grep -qx "$ds_module" "$DS_RAM/moduli-verifica" || {\n            ds_error "Modulo richiesto assente: $ds_module"; return 1;\n        }\n    done\n}\n\n', 'stage-exitrd.sh': '#!/bin/bash\n# Sourced by dracut-pre-pivot; isolate all variables, traps and shell options.\n# This prepares ordinary shutdown. It never invokes /shutdown or cryptsetup.\n(\n    set -eu\n    umask 077\n    export PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C\n    holder=\'\'\n    stage=\'\'\n    holder_mounted=0\n    published=0\n    log_bound=0\n    mounted=0\n    reason=\'preparation interrupted\'\n    cleanup() {\n        local rc=$? cleanup_failed=0\n        trap - EXIT\n        if [[ $published != 1 ]]; then\n            if [[ $log_bound == 1 ]]; then\n                umount "$stage/log" || cleanup_failed=1\n            fi\n            if [[ $mounted == 1 ]]; then\n                umount "$stage" || cleanup_failed=1\n            fi\n        fi\n        # Never recursively remove a mount tree, or touch the published mount.\n        # A failed unmount can leave private staging in RAM, not a partial exitrd.\n        if [[ -n $stage ]]; then\n            rmdir "$stage" 2>/dev/null || cleanup_failed=1\n        fi\n        if [[ $holder_mounted == 1 ]]; then\n            umount "$holder" || cleanup_failed=1\n        fi\n        if [[ -n $holder ]]; then\n            rmdir "$holder" 2>/dev/null || cleanup_failed=1\n        fi\n        if [[ $published != 1 ]]; then\n            printf \'<3>v56-exitrd: NOT READY: %s (status %s)\\n\' "$reason" "$rc" >/dev/kmsg || :\n            printf \'v56-exitrd: NOT READY: %s\\n\' "$reason" >&2\n        fi\n        if [[ $cleanup_failed == 1 ]]; then\n            printf \'<4>v56-exitrd: staging cleanup incomplete; no forced unmount performed\\n\' >/dev/kmsg || :\n            printf \'v56-exitrd: staging cleanup incomplete; no forced unmount performed\\n\' >&2\n        fi\n        exit "$rc"\n    }\n    trap cleanup EXIT\n    trap \'exit 1\' HUP INT TERM\n    fail() { reason=$1; exit 1; }\n\n    [[ -d /run && ! -L /run ]] || fail \'/run is not a real directory\'\n    [[ $(findmnt -nro FSTYPE -T /run) == tmpfs ]] || fail \'/run is not tmpfs\'\n    # Relabeling for an SELinux-enabled host is deliberately not implemented.\n    [[ ! -e /sys/fs/selinux/enforce ]] || fail \'SELinux support requires a separate review\'\n    read -r bootargs </proc/cmdline || fail \'kernel command line could not be read\'\n    # dracut-getarg understands quoted argument names; plain shell word\n    # splitting below does not. Reject quoted arguments instead of overlooking\n    # a quoted emergency-shell override.\n    case "$bootargs" in\n        *\\"*|*\\\'*) fail \'quoted kernel arguments need a separate review\' ;;\n    esac\n    for arg in $bootargs; do\n        case "$arg" in\n            rd.break|rd.break=*|rdbreak|rdbreak=*|rd.shell|rd.shell=*|rdshell|rdshell=*|rd.emergency|rd.emergency=*)\n                fail \'shutdown debug/emergency override in kernel command line\' ;;\n        esac\n    done\n    [[ ! -L /run/initramfs ]] || fail \'initramfs path is a symlink\'\n    mkdir -p /run/initramfs || fail \'shutdown directory could not be created\'\n    mountpoint -q /run/initramfs && fail \'another shutdown environment is already mounted\'\n    [[ ! -e /run/initramfs/bin/sh && ! -L /run/initramfs/bin/sh &&\n       ! -e /run/initramfs/shutdown && ! -L /run/initramfs/shutdown ]] || fail \'another shutdown environment already exists\'\n    # Preserve only the known log directory and the optional preparation marker.\n    for path in /run/initramfs/* /run/initramfs/.[!.]* /run/initramfs/..?*; do\n        [[ -e $path || -L $path ]] || continue\n        case "$path" in\n            /run/initramfs/log) [[ -d $path && ! -L $path ]] || fail \'invalid boot log path\' ;;\n            /run/initramfs/.need_shutdown) [[ -f $path && ! -L $path ]] || fail \'invalid preparation marker\' ;;\n            *) fail \'unexpected content in existing shutdown directory\' ;;\n        esac\n    done\n    # The archive was generated and path-audited at build time; Heads signs the\n    # containing initramfs. This hash also detects a mismatched/incomplete copy.\n    reason=\'payload hash check failed\'\n    (cd /usr/lib/v56-exitrd && sha256sum --status -c payload.sha256) || fail "$reason"\n\n    # Linux forbids MS_MOVE from a shared parent, but allows a private mount\n    # to be moved onto a shared destination. Give the payload its own private\n    # parent; never change propagation on /, /run or the original boot logs.\n    # https://docs.kernel.org/filesystems/sharedsubtree.html (Move semantics)\n    holder=$(mktemp -d /run/v56-exitrd-stage.XXXXXX) || fail \'staging directory could not be created\'\n    mount -t tmpfs -o size=1M,noswap,nodev,nosuid,noexec,mode=0700 tmpfs "$holder" || fail \'could not allocate staging parent\'\n    holder_mounted=1\n    mount --make-rprivate "$holder" || fail \'could not isolate staging parent\'\n    read -r fs opts propagation < <(findmnt -nro FSTYPE,OPTIONS,PROPAGATION -M "$holder") || fail \'staging parent could not be verified\'\n    [[ $fs == tmpfs && ,$opts, == *,noswap,* && ,$opts, == *,nodev,* &&\n       ,$opts, == *,nosuid,* && ,$opts, == *,noexec,* && $propagation == private ]] || fail \'unexpected staging parent options or propagation\'\n    stage="$holder/payload"\n    mkdir "$stage" || fail \'payload mount directory could not be created\'\n    reason=\'could not allocate nonswappable shutdown memory\'\n    mount -t tmpfs -o size=256M,noswap,nodev,nosuid,mode=0700 tmpfs "$stage" || fail "$reason"\n    mounted=1\n    read -r fs opts propagation < <(findmnt -nro FSTYPE,OPTIONS,PROPAGATION -M "$stage") || fail \'shutdown memory mount could not be verified\'\n    [[ $fs == tmpfs && ,$opts, == *,noswap,* && ,$opts, == *,nodev,* &&\n       ,$opts, == *,nosuid,* && ,$opts, != *,noexec,* && $propagation == private ]] || fail \'unexpected shutdown memory options or propagation\'\n    reason=\'payload extraction failed\'\n    (cd "$stage" && cpio --quiet --extract --make-directories --no-absolute-filenames < /usr/lib/v56-exitrd/payload.cpio) || fail "$reason"\n    reason=\'shutdown files did not pass integrity checks\'\n    (cd "$stage" && sha256sum --status -c etc/v56-exitrd/SHA256SUMS) || fail "$reason"\n    for path in bin/sh shutdown usr/sbin/cryptsetup usr/sbin/dmsetup; do\n        [[ -x $stage/$path ]] || fail "missing shutdown executable: $path"\n    done\n    for path in secret.key luks etc/crypttab etc/shadow; do\n        [[ ! -e $stage/$path && ! -L $stage/$path ]] || fail "unexpected unlock material: $path"\n    done\n    [[ -d $stage/log && ! -L $stage/log ]] || fail \'invalid payload log directory\'\n    [[ -f $stage/etc/cmdline.d/00-v56-exitrd.conf ]] || fail \'missing shutdown emergency policy\'\n    [[ $(cat "$stage/etc/cmdline.d/00-v56-exitrd.conf") == \'rd.shell=0 rd.emergency=poweroff\' ]] || fail \'invalid shutdown emergency policy\'\n    # Do not run a second systemd or the shutdown script as a boot-time test.\n    reason=\'shutdown shell could not start\'\n    chroot "$stage" /bin/sh -c \':\' || fail "$reason"\n    if [[ -d /run/initramfs/log ]]; then\n        reason=\'could not preserve existing boot logs\'\n        mount --bind /run/initramfs/log "$stage/log" || fail "$reason"\n        log_bound=1\n        # A bind from a shared /run inherits its peer group. Isolate only this\n        # new bind so it cannot propagate staging operations to the original.\n        mount --make-private "$stage/log" || fail \'could not isolate retained boot log mount\'\n        [[ $(findmnt -nro PROPAGATION -M "$stage/log") == private ]] || fail \'retained boot log propagation not verified\'\n    fi\n    reason=\'could not publish complete shutdown environment\'\n    cp /usr/lib/v56-exitrd/payload.sha256 "$stage/etc/v56-exitrd/READY" || fail \'readiness record could not be created\'\n    # Keep catchable signals from interrupting the bookkeeping immediately\n    # after the atomic move. Cleanup must never mistake publication for failure.\n    trap \'\' HUP INT TERM\n    if mount --move "$stage" /run/initramfs; then\n        published=1\n        mounted=0\n        log_bound=0\n    else\n        trap \'exit 1\' HUP INT TERM\n        fail "$reason"\n    fi\n    trap \'exit 1\' HUP INT TERM\n    printf \'<6>v56-exitrd: READY: clean standard shutdown environment retained in RAM\\n\' >/dev/kmsg || :\n) || :\n# dracut sources hooks; preserve the caller\'s shell and normal boot semantics.\n# The OR-list suppresses inherited errexit; every critical operation above\n# therefore has an explicit failure check instead of depending on set -e.\n:\n', 'module-setup.sh': '#!/bin/bash\n# Independent addon: the existing datashur-maint module remains unchanged.\n# Optional until the tested integration is explicitly enabled. Installing this\n# directory alone must not change unrelated kernel updates during the trial.\ncheck() { return 255; }\ndepends() { echo \'datashur-maint\'; return 0; }\nv56_exitrd_fatal() {\n    dfatal \'V56 exitrd: incomplete shutdown payload; image build aborted.\'\n    # dracut103 does not act on module_install\'s return status. Returning 1\n    # would allow a seemingly successful candidate without the new component.\n    exit 1\n}\ninstall() {\n    local work\n    . /usr/local/lib/datashur-maint/common.sh || v56_exitrd_fatal\n    ds_build_guard || v56_exitrd_fatal\n    work=$(mktemp -d "$DS_RAM/tmp/v56-exitrd.XXXXXX") || v56_exitrd_fatal\n    # The builder creates a separate generic environment, never a copy of this\n    # initdir (which contains the detached LUKS header).\n    /usr/bin/python3 -I /usr/local/lib/v56-exitrd/payload-builder.py build \\\n        --work "$work" --output "$work/payload.cpio" \\\n        --manifest "$work/metadata.json" --kernel "$kernel" || v56_exitrd_fatal\n    inst_dir /usr/lib/v56-exitrd || v56_exitrd_fatal\n    inst_simple "$work/payload.cpio" /usr/lib/v56-exitrd/payload.cpio || v56_exitrd_fatal\n    inst_simple "$work/metadata.json" /usr/lib/v56-exitrd/metadata.json || v56_exitrd_fatal\n    (cd "$work" && sha256sum payload.cpio) > "$initdir/usr/lib/v56-exitrd/payload.sha256" || v56_exitrd_fatal\n    inst_multiple bash cpio sha256sum mount umount mountpoint findmnt \\\n        mkdir rmdir mktemp chroot cat cp || v56_exitrd_fatal\n    inst_hook pre-pivot 98 "$moddir/stage-exitrd.sh" || v56_exitrd_fatal\n    # Clean build products are retained in the maintenance tmpfs for inspection\n    # and disappear on datashur-maint finish. No persistent copy is created here.\n}\n'}
BASELINE_PROFILES = [{'name': 'original-v56', 'common_sha256': '16aca3af98b02c9761c21abfa0c1196a03f81a0ad6413d6c9c7d16ef892af0a0', 'files': {'/usr/local/sbin/datashur-maint': 'e61728e43425d9f2eeea1c886ec91b30d3749a0c6440c20905b732197d6e9b1d', '/usr/lib/dracut/modules.d/99datashur-maint/module-setup.sh': 'b6d2f4187bdeb0bcd8319b27ab3a4943d5fa1a56212b0fb9d0f07782d3ec53af', '/etc/dracut.conf.d/99-datashur-maint.conf': '63ed9879703da3253a136c3fd1c4043457bb032bef96e8b09f57ad3e555d42b7'}}, {'name': 'reviewed-public', 'common_sha256': 'c06ba33328f0cfb378735597a43b0ec259c0c36425ca776072f476a9e91b63f1', 'files': {'/usr/local/sbin/datashur-maint': '6b26a61d033c97b72805ab42bb1ed1e7cd9463c993be0647279333c104f61feb', '/usr/lib/dracut/modules.d/99datashur-maint/module-setup.sh': 'b6d2f4187bdeb0bcd8319b27ab3a4943d5fa1a56212b0fb9d0f07782d3ec53af', '/etc/dracut.conf.d/99-datashur-maint.conf': '63ed9879703da3253a136c3fd1c4043457bb032bef96e8b09f57ad3e555d42b7'}}, {'name': 'reviewed-r6', 'common_sha256': 'c06ba33328f0cfb378735597a43b0ec259c0c36425ca776072f476a9e91b63f1', 'files': {'/usr/local/sbin/datashur-maint': '6b26a61d033c97b72805ab42bb1ed1e7cd9463c993be0647279333c104f61feb', '/usr/lib/dracut/modules.d/99datashur-maint/module-setup.sh': 'b6d2f4187bdeb0bcd8319b27ab3a4943d5fa1a56212b0fb9d0f07782d3ec53af', '/etc/dracut.conf.d/99-datashur-maint.conf': '954a7cc327aa59a8f0244dfd1144ab849251ff368bb35ee2457686cf7ebecb14'}}]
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
