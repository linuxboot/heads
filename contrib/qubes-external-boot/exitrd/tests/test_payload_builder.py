"""Pure tests: no dracut execution, mounts, block devices or root required."""
import importlib.util
import os
import select
import signal
import subprocess
import tempfile
import time
from pathlib import Path
import stat
import struct
import sys
import unittest
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "payload-builder.py"
spec = importlib.util.spec_from_file_location("exitrd_payload_builder", SOURCE)
b = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = b
spec.loader.exec_module(b)


def regular(name, data=b"#!/bin/sh\nexit 0\n", mode=0o755):
    return b.Entry(name, stat.S_IFREG | mode, data)


def inert_elf():
    data = bytearray(64)
    data[:6] = b"\x7fELF\x02\x01"
    struct.pack_into("<H", data, 18, 62)
    struct.pack_into("<HH", data, 54, 56, 0)
    return bytes(data)


def shared_elf(needed=None, runpath=None, flags_1=0, interp=None):
    """A synthetic ELF64 shared object; parsed only, never loaded or executed."""
    data = bytearray(512)
    data[:16] = b"\x7fELF\x02\x01\x01" + b"\0" * 9
    struct.pack_into("<HHIQQQIHHHHHH", data, 16,
                     3, 62, 1, 0x1000, 64, 0, 0, 64, 56, 3 if interp else 2, 0, 0, 0)
    strings = bytearray(b"\0")
    dynamic = []
    if needed is not None:
        dynamic.append((1, len(strings)))
        strings.extend(needed.encode("ascii") + b"\0")
    if runpath is not None:
        dynamic.append((29, len(strings)))
        strings.extend(runpath.encode("ascii") + b"\0")
    if flags_1:
        dynamic.append((0x6FFFFFFB, flags_1))
    dynamic.extend(((5, 0x1190), (10, len(strings)), (0, 0)))
    struct.pack_into("<IIQQQQQQ", data, 64,
                     1, 5, 0, 0x1000, 0, len(data), len(data), 0x1000)
    struct.pack_into("<IIQQQQQQ", data, 120,
                     2, 4, 256, 0x1100, 0, len(dynamic) * 16, len(dynamic) * 16, 8)
    data[400:400 + len(strings)] = strings
    if interp:
        path = interp.encode("ascii") + b"\0"
        struct.pack_into("<IIQQQQQQ", data, 176,
                         3, 4, 448, 0x11C0, 0, len(path), len(path), 1)
        data[448:448 + len(path)] = path
    for index, item in enumerate(dynamic):
        struct.pack_into("<qQ", data, 256 + 16 * index, *item)
    return bytes(data)


def minimal():
    entries = {".": b.Entry(".", stat.S_IFDIR | 0o755), "log": b.Entry("log", stat.S_IFDIR | 0o700)}
    files = set(b.REQUIRED) | {"lib/dracut-lib.sh", "lib/dracut-dev-lib.sh", "lib/dracut/modules.txt", "var/lib/dracut/hooks/shutdown/25-dm-shutdown.sh", b.EMERGENCY_POLICY}
    for name in files:
        for parent in Path(name).parents:
            if str(parent) != ".":
                entries[str(parent)] = b.Entry(str(parent), stat.S_IFDIR | 0o755)
        entries[name] = regular(name)
    for alias in ("usr/bin/dracut-getarg", "usr/bin/dracut-getargs"):
        entries[alias] = b.Entry(alias, stat.S_IFLNK | 0o777, b"dracut-util")
    entries["usr/bin/dracut-util"] = regular("usr/bin/dracut-util", inert_elf())
    entries["lib/dracut/modules.txt"] = regular("lib/dracut/modules.txt", b"base\nshutdown\ndm\nudev-rules\n", 0o644)
    entries[b.EMERGENCY_POLICY] = regular(b.EMERGENCY_POLICY, b.EMERGENCY_CONTENT, 0o600)
    return entries


def with_systemd_config(util_dir="/usr/lib/systemd"):
    entries = minimal()
    config = (f'systemdutildir="{util_dir}"\n'
              f'systemdsystemunitdir="{util_dir}/system"\n'
              'systemdsystemconfdir="/etc/systemd/system"\n'
              'systemdnetworkconfdir="/etc/systemd/network"\n').encode("ascii")
    for path in ("etc/conf.d/systemd.conf", util_dir.lstrip("/") + "/systemd-udevd"):
        for parent in Path(path).parents:
            if str(parent) != ".":
                entries[str(parent)] = b.Entry(str(parent), stat.S_IFDIR | 0o755)
    entries["etc/conf.d/systemd.conf"] = regular("etc/conf.d/systemd.conf", config, 0o644)
    daemon = util_dir.lstrip("/") + "/systemd-udevd"
    entries[daemon] = regular(daemon, inert_elf())
    return entries


class ArchiveTests(unittest.TestCase):
    def test_standard_systemd_config_survives_normalization_and_roundtrip(self):
        for util_dir in ("/usr/lib/systemd", "/lib/systemd"):
            with self.subTest(util_dir=util_dir):
                entries = with_systemd_config(util_dir)
                original = entries[b.SYSTEMD_CONFIG].data
                del entries[b.EMERGENCY_POLICY]
                normalized = b.normalize_generated(b.parse_newc(b.pack_newc(entries)))
                b.validate_payload(b.parse_newc(b.pack_newc(normalized)))
                self.assertEqual(normalized[b.SYSTEMD_CONFIG].data, original)

    def test_systemd_config_rejects_shell_code_and_unreviewed_assignments(self):
        original = with_systemd_config()[b.SYSTEMD_CONFIG].data
        variants = (
            original + b'EXTRA="value"\n',
            original + b'systemdutildir="/usr/lib/systemd"\n',
            original.replace(b'/usr/lib/systemd"', b'/tmp/systemd"'),
            original.replace(b'/etc/systemd/network', b'/etc/custom/network'),
            original.replace(b'/usr/lib/systemd"', b'$(touch /tmp/SHOULD_NOT_RUN)"'),
            original.replace(b'/usr/lib/systemd"', b'`id`"'),
            original.replace(b'/usr/lib/systemd"', b'/usr/lib/systemd"; id #'),
            b'\n'.join(original.splitlines()[:-1]) + b'\n',
            original.replace(b'\n', b'\r\n'),
        )
        for number, content in enumerate(variants):
            entries = with_systemd_config()
            entries[b.SYSTEMD_CONFIG] = regular(b.SYSTEMD_CONFIG, content, 0o644)
            with self.subTest(number=number), self.assertRaisesRegex(b.BuildError, "four reviewed"):
                b.validate_payload(entries)

    def test_systemd_config_must_be_regular_not_link_or_directory(self):
        for mode, data in ((stat.S_IFLNK | 0o777, b"other.conf"),
                           (stat.S_IFDIR | 0o755, b"")):
            entries = with_systemd_config()
            entries[b.SYSTEMD_CONFIG] = b.Entry(b.SYSTEMD_CONFIG, mode, data)
            with self.subTest(mode=mode), self.assertRaisesRegex(b.BuildError, "regular file"):
                b.validate_payload(entries)

    def test_systemd_config_requires_matching_daemon_in_archive(self):
        name = "usr/lib/systemd/systemd-udevd"
        cases = (None, regular(name, b"#!/bin/sh\nexit 0\n"),
                 regular(name, inert_elf(), 0o644),
                 b.Entry(name, stat.S_IFDIR | 0o755))
        for entry in cases:
            entries = with_systemd_config()
            if entry is None:
                del entries[name]
            else:
                entries[name] = entry
            with self.subTest(entry=entry), self.assertRaises(b.BuildError):
                b.validate_payload(entries)

    def test_other_conf_d_files_remain_rejected(self):
        entries = with_systemd_config()
        entries["etc/conf.d/custom.conf"] = regular("etc/conf.d/custom.conf", b"anything", 0o644)
        with self.assertRaisesRegex(b.BuildError, "Unexpected host configuration"):
            b.validate_payload(entries)

    def test_systemd_config_writable_by_others_remains_rejected(self):
        entries = with_systemd_config()
        original = entries[b.SYSTEMD_CONFIG]
        entries[b.SYSTEMD_CONFIG] = regular(b.SYSTEMD_CONFIG, original.data, 0o666)
        with self.assertRaisesRegex(b.BuildError, "Writable-by-others"):
            b.validate_payload(entries)

    def test_roundtrip_and_required_components(self):
        entries = b.parse_newc(b.pack_newc(minimal()))
        b.validate_payload(entries)

    def test_explicit_ancestor_must_be_directory_but_implicit_parent_is_valid(self):
        entries = minimal()
        entries["usr/share/example/note"] = regular("usr/share/example/note")
        b.validate_payload(entries)
        entries["usr/share/example"] = regular("usr/share/example")
        with self.assertRaises(b.BuildError):
            b.validate_payload(entries)

    def test_deep_implicit_parents_shared_by_siblings(self):
        class CountedEntries(dict):
            lookups = 0

            def __getitem__(self, name):
                self.lookups += 1
                return super().__getitem__(name)

            def get(self, *args):
                self.lookups += 1
                return super().get(*args)

        parent = "usr/" + "d/" * 64
        names = [parent + str(i) for i in range(32)]
        entries = CountedEntries((name, regular(name)) for name in names)
        b.validate_paths(entries)
        # Bound dictionary probes rather than measuring platform-specific timings.
        self.assertLess(entries.lookups, 64 + 4 * len(names))
        entries["usr/d"] = regular("usr/d")
        with self.assertRaisesRegex(b.BuildError, "non-directory ancestor"):
            b.validate_paths(entries)

    def test_non_directory_ancestor_reports_child_in_archive_order(self):
        # '-' sorts before '/', separating a parent and its descendants.
        files = {"usr/tool": regular("usr/tool"), "usr/tool-alt": regular("usr/tool-alt")}
        b.validate_paths(files)
        child = "usr/tool/z"
        link = b.Entry(child, stat.S_IFLNK | 0o777, b"../tool-alt")
        entries = {child: link, "usr/tool/a": regular("usr/tool/a"), **files}
        with self.assertRaisesRegex(b.BuildError, "non-directory ancestor: " + child):
            b.validate_paths(entries)

    def test_required_log_directory_cannot_be_omitted(self):
        entries = minimal()
        del entries["log"]
        with self.assertRaises(b.BuildError):
            b.validate_payload(entries)

    def test_path_traversal_rejected(self):
        for name in ("../secret", "/root/key", "usr/../root/key", "etc//test", "etc/a\nb", "etc/a\\b"):
            with self.subTest(name=name), self.assertRaises(b.BuildError):
                b.canonical_name(name)

    def test_newc_fields_reject_non_hex_integer_spellings(self):
        blob = b.pack_newc({"data": regular("data", b"data", 0o600)})
        # Alter one numeric field without changing its value. int(..., 16)
        # accepts these spellings, but newc requires eight ASCII hex digits.
        for index in range(13):
            offset = 6 + index * 8
            field = blob[offset:offset + 8]
            variants = (b" " + field[1:], field[1:] + b" ",
                        b"+" + field[1:], b"0x" + field[2:],
                        field[:1] + b"_" + field[2:])
            for replacement in variants:
                with self.subTest(field=index, replacement=replacement):
                    changed = blob[:offset] + replacement + blob[offset + 8:]
                    with self.assertRaises(b.BuildError):
                        b.parse_newc(changed)

    def test_newc_fields_reject_negative_values(self):
        blob = b.pack_newc({"data": regular("data", b"data", 0o600)})
        for index in (0, 6):  # inode and size: neither may contain a sign.
            offset = 6 + index * 8
            with self.subTest(field=index), self.assertRaises(b.BuildError):
                b.parse_newc(blob[:offset] + b"-0000100" + blob[offset + 8:])

    def test_newc_fields_accept_uppercase_hex(self):
        blob = b.pack_newc({"data": regular("data", b"data", 0o644)})
        changed = blob[:6] + blob[6:110].upper() + blob[110:]
        entries = b.parse_newc(changed)
        self.assertEqual(entries["data"].data, b"data")
        self.assertEqual(entries["data"].mode, stat.S_IFREG | 0o644)

    def test_truncated_and_second_archive_rejected(self):
        blob = b.pack_newc(minimal())
        for changed in (blob[:50], blob + blob, b"not-a-cpio"):
            with self.subTest(size=len(changed)), self.assertRaises(b.BuildError):
                b.parse_newc(changed)

    def test_sensitive_paths_and_magic_rejected(self):
        for name in ("secret.key", "luks/header.img", "etc/crypttab", "etc/shadow", "home/user/file", "root/file", "etc/machine-id", "etc/cmdline.d/from-host.conf"):
            entries = minimal()
            entries[name] = regular(name)
            with self.subTest(name=name), self.assertRaises(b.BuildError):
                b.validate_paths(entries)
        entries = minimal()
        entries["usr/lib64/innocent.so"] = regular("usr/lib64/innocent.so", b"LUKS\xba\xbe" + b"x" * 20)
        with self.assertRaises(b.BuildError):
            b.validate_paths(entries)

    def test_extra_module_rejected(self):
        entries = minimal()
        entries["lib/dracut/modules.txt"] = regular("lib/dracut/modules.txt", b"base shutdown dm udev-rules crypt")
        with self.assertRaises(b.BuildError):
            b.validate_payload(entries)

    def test_missing_cryptsetup_rejected(self):
        entries = minimal()
        del entries["usr/sbin/cryptsetup"]
        with self.assertRaises(b.BuildError):
            b.validate_payload(entries)

    def test_bad_emergency_policy_rejected(self):
        entries = minimal()
        entries[b.EMERGENCY_POLICY] = regular(b.EMERGENCY_POLICY, b"rd.shell=1\n")
        with self.assertRaises(b.BuildError):
            b.validate_payload(entries)

    def test_emergency_policy_requires_regular_file_with_exact_content(self):
        variants = (None,
                    b.Entry(b.EMERGENCY_POLICY, stat.S_IFDIR | 0o755),
                    b.Entry(b.EMERGENCY_POLICY, stat.S_IFLNK | 0o777, b"../os-release"),
                    regular(b.EMERGENCY_POLICY, b"", 0o600),
                    regular(b.EMERGENCY_POLICY, b.EMERGENCY_CONTENT + b"\n", 0o600))
        for policy in variants:
            entries = minimal()
            # Even a link resolving to the reviewed bytes must not stand in
            # for the policy file itself.
            entries["etc/os-release"] = regular("etc/os-release", b.EMERGENCY_CONTENT, 0o644)
            if policy is None:
                del entries[b.EMERGENCY_POLICY]
            else:
                entries[b.EMERGENCY_POLICY] = policy
            with self.subTest(policy=policy), self.assertRaises(b.BuildError):
                b.validate_payload(entries)

    def test_symlinks_resolve_inside_archive(self):
        entries = minimal()
        entries["usr/bin/bash"] = regular("usr/bin/bash")
        entries["bin/sh"] = b.Entry("bin/sh", stat.S_IFLNK | 0o777, b"../usr/bin/bash")
        self.assertEqual(b.resolve_entry(entries, "bin/sh"), "usr/bin/bash")
        b.validate_payload(entries)

    def test_link_expansion_preserves_the_suffix_at_the_visit_limit(self):
        target = "usr/lib/tools/bin/sh"
        entries = {target: regular(target)}
        for i in range(41):
            name = f"usr/link{i}"
            destination = f"link{i + 1}/." if i < 40 else "lib/tools"
            entries[name] = b.Entry(name, stat.S_IFLNK | 0o777, destination.encode("ascii"))
        self.assertEqual(b.resolve_entry(entries, "usr/link1/bin/sh"), target)
        with self.assertRaisesRegex(b.BuildError, "symlink cycle"):
            b.resolve_entry(entries, "usr/link0/bin/sh")

    def test_stored_symlink_target_must_fit_tmpfs_before_resolution(self):
        entries = minimal()
        entries["bin/x"] = regular("bin/x")
        for suffix in (b"x", b"/x"):
            target = b"./" * 2047 + suffix
            entries["bin/sh"] = b.Entry("bin/sh", stat.S_IFLNK | 0o777, target)
            archive = b.parse_newc(b.pack_newc(entries))
            with self.subTest(length=len(target)):
                if len(target) == 4095:
                    b.validate_payload(archive)
                else:
                    with self.assertRaisesRegex(b.BuildError, "symlink target is too long"):
                        b.validate_payload(archive)

    def test_shell_link_cannot_traverse_missing_directory_or_regular_file_before_dotdot(self):
        for intermediate in (None, regular("bin/missing")):
            entries = minimal()
            entries["bin/bash"] = regular("bin/bash")
            entries["bin/sh"] = b.Entry("bin/sh", stat.S_IFLNK | 0o777, b"missing/../bash")
            if intermediate is not None:
                entries["bin/missing"] = intermediate
            with self.subTest(intermediate=intermediate):
                with self.assertRaises(b.BuildError):
                    b.validate_payload(b.parse_newc(b.pack_newc(entries)))
                del entries[b.EMERGENCY_POLICY]
                with self.assertRaises(b.BuildError):
                    b.normalize_generated(entries)

    def test_shell_link_can_traverse_explicit_implicit_and_symlinked_directories(self):
        for kind in ("explicit", "implicit", "symlink"):
            entries = minimal()
            entries["bin/bash"] = regular("bin/bash")
            entries["bin/sh"] = b.Entry("bin/sh", stat.S_IFLNK | 0o777, b"directory/../bash")
            if kind == "explicit":
                entries["bin/directory"] = b.Entry("bin/directory", stat.S_IFDIR | 0o755)
            elif kind == "implicit":
                entries["bin/directory/child"] = regular("bin/directory/child")
            else:
                entries["bin/other/child"] = regular("bin/other/child")
                entries["bin/directory"] = b.Entry("bin/directory", stat.S_IFLNK | 0o777, b"other")
            with self.subTest(kind=kind):
                b.validate_payload(b.parse_newc(b.pack_newc(entries)))
                self.assertEqual(b.resolve_entry(entries, "bin/sh"), "bin/bash")

    def test_allowed_runtime_links_can_point_outside_the_static_inventory(self):
        entries = minimal()
        for name, target in (("etc/mtab", b"../proc/self/mounts"), ("var/run", b"../run"),
                             ("var/lock", b"../run/lock"), ("var/log", b"../run/log")):
            entries[name] = b.Entry(name, stat.S_IFLNK | 0o777, target)
        b.validate_payload(entries)

    def test_absolute_links_are_normalized_before_staging(self):
        entries = minimal()
        del entries[b.EMERGENCY_POLICY]
        entries["usr/bin/bash"] = regular("usr/bin/bash")
        entries["bin/sh"] = b.Entry("bin/sh", stat.S_IFLNK | 0o777, b"/usr/bin/bash")
        with self.assertRaises(b.BuildError):
            b.validate_paths(entries)
        result = b.normalize_generated(entries)
        self.assertEqual(result["bin/sh"].data, b"../usr/bin/bash")
        self.assertTrue(stat.S_ISDIR(result["log"].mode))
        b.validate_payload(result)

    def test_log_directory_contains_no_files(self):
        entries = minimal()
        entries["log/boot.log"] = regular("log/boot.log", b"historical data")
        with self.assertRaises(b.BuildError):
            b.validate_paths(entries)

    def test_modified_standard_script_fails_source_comparison(self):
        entries = minimal()
        hashes = {
            "/usr/lib/dracut/modules.d/99shutdown/shutdown.sh": "0" * 64,
            "/usr/lib/dracut/modules.d/99base/dracut-lib.sh": "0" * 64,
            "/usr/lib/dracut/modules.d/99base/dracut-dev-lib.sh": "0" * 64,
            "/usr/lib/dracut/modules.d/90dm/dm-shutdown.sh": "0" * 64,
        }
        with self.assertRaises(b.BuildError):
            b.verify_installed_bytes(entries, hashes)

    def test_symlink_escape_loop_and_descendant_rejected(self):
        for target in (b"../../secret", b"sh"):
            entries = minimal()
            entries["bin/sh"] = b.Entry("bin/sh", stat.S_IFLNK | 0o777, target)
            with self.subTest(target=target), self.assertRaises(b.BuildError):
                b.validate_paths(entries)
        entries = minimal()
        entries["lib"] = b.Entry("lib", stat.S_IFLNK | 0o777, b"usr/lib")
        entries["usr/lib"] = b.Entry("usr/lib", stat.S_IFDIR | 0o755)
        with self.assertRaises(b.BuildError):
            b.validate_paths(entries)

    def test_only_reviewed_char_nodes(self):
        entries = minimal()
        entries["dev"] = b.Entry("dev", stat.S_IFDIR | 0o755)
        entries["dev/null"] = b.Entry("dev/null", stat.S_IFCHR | 0o666, b"", 1, 3)
        b.validate_paths(entries)
        entries["dev/mem"] = b.Entry("dev/mem", stat.S_IFCHR | 0o600, b"", 1, 1)
        with self.assertRaises(b.BuildError):
            b.validate_paths(entries)

    def test_non_root_archive_rejected(self):
        blob = bytearray(b.pack_newc(minimal()))
        blob[22:30] = b"000003e8"
        with self.assertRaises(b.BuildError):
            b.parse_newc(bytes(blob))

    def test_hardlink_rejected(self):
        blob = bytearray(b.pack_newc({"foo": regular("foo")}))
        blob[38:46] = b"00000002"
        with self.assertRaises(b.BuildError):
            b.parse_newc(bytes(blob))

    def test_generated_host_metadata_normalized(self):
        entries = {"etc/passwd": regular("etc/passwd", b"root:x:0:0:Name:/private:/bin/sh\n"),
                   "etc/group": regular("etc/group", b"disk:x:6:alice,bob\n"),
                   "etc/ld.so.conf": regular("etc/ld.so.conf", b"/home/user/lib\n"),
                   "etc/ld.so.conf.d/example.conf": regular("etc/ld.so.conf.d/example.conf", b"/other\n")}
        result = b.normalize_generated(entries)
        self.assertNotIn("etc/ld.so.conf", result)
        self.assertNotIn("etc/ld.so.conf.d/example.conf", result)
        self.assertNotIn(b"private", result["etc/passwd"].data)
        self.assertEqual(result["etc/group"].data, b"disk:*:6:\n")
        self.assertEqual(result[b.EMERGENCY_POLICY].data, b.EMERGENCY_CONTENT)

    def test_suid_and_socket_rejected(self):
        for mode in (stat.S_IFREG | 0o4755, stat.S_IFSOCK | 0o600):
            with self.subTest(mode=mode), self.assertRaises(b.BuildError):
                b.parse_newc(b.pack_newc({"bad": b.Entry("bad", mode)}))

    def test_generated_mount_setuid_normalized_then_final_parse_is_strict(self):
        entries = minimal()
        del entries[b.EMERGENCY_POLICY]
        for name in ("usr/bin/mount", "usr/bin/umount"):
            entries[name] = regular(name, inert_elf(), 0o4755)
        raw = b.pack_newc(entries)
        with self.assertRaisesRegex(b.BuildError, "usr/bin/mount.*4755"):
            b.parse_newc(raw)
        generated = b.parse_newc(raw, allow_generated_setuid=True)
        normalized = b.normalize_generated(generated)
        for name in ("usr/bin/mount", "usr/bin/umount"):
            self.assertEqual(normalized[name].mode, stat.S_IFREG | 0o755)
            self.assertEqual(normalized[name].data, entries[name].data)
            self.assertEqual(generated[name].mode, stat.S_IFREG | 0o4755)
        final = b.parse_newc(b.pack_newc(normalized))
        b.validate_payload(final)

    def test_generated_exception_rejects_other_names_modes_and_file_types(self):
        cases = [
            ("usr/bin/other", stat.S_IFREG | 0o4755, inert_elf()),
            ("bin/mount", stat.S_IFREG | 0o4755, inert_elf()),
            ("usr/bin/mount", stat.S_IFREG | 0o2755, inert_elf()),
            ("usr/bin/mount", stat.S_IFREG | 0o6755, inert_elf()),
            ("usr/bin/mount", stat.S_IFREG | 0o4750, inert_elf()),
            ("usr/bin/mount", stat.S_IFREG | 0o4777, inert_elf()),
            ("usr/bin/mount", stat.S_IFDIR | 0o4755, b""),
            ("usr/bin/mount", stat.S_IFLNK | 0o4755, b"other"),
            ("usr/bin/mount", stat.S_IFREG | 0o4755, b"#!/bin/sh\nexit 0\n"),
        ]
        for name, mode, data in cases:
            entries = {name: b.Entry(name, mode, data)}
            with self.subTest(name=name, mode=oct(mode), data=data[:4]):
                with self.assertRaises(b.BuildError):
                    b.parse_newc(b.pack_newc(entries), allow_generated_setuid=True)
                with self.assertRaises(b.BuildError):
                    b.normalize_generated(entries)

    def test_generated_mount_still_requires_root_archive_ownership(self):
        entry = regular("usr/bin/mount", inert_elf(), 0o4755)
        for offset in (22, 30):
            blob = bytearray(b.pack_newc({entry.name: entry}))
            blob[offset:offset + 8] = b"000003e8"
            with self.subTest(offset=offset), self.assertRaises(b.BuildError):
                b.parse_newc(bytes(blob), allow_generated_setuid=True)

    def test_final_validator_rejects_special_bits_without_using_parser(self):
        for name, mode in (("usr/bin/mount", stat.S_IFREG | 0o4755),
                           ("usr/bin/umount", stat.S_IFREG | 0o2755),
                           (".", stat.S_IFDIR | 0o2755)):
            entries = minimal()
            entries[name] = b.Entry(name, mode, inert_elf() if name != "." else b"")
            with self.subTest(name=name), self.assertRaisesRegex(b.BuildError, "final payload"):
                b.validate_payload(entries)

    def test_normalized_mount_bytes_must_match_installed_source(self):
        entries = minimal()
        del entries[b.EMERGENCY_POLICY]
        entries["usr/bin/mount"] = regular("usr/bin/mount", inert_elf(), 0o4755)
        for name in b.REQUIRED:
            if name not in ("shutdown", "usr/bin/mount"):
                entries[name] = regular(name, inert_elf())
        normalized = b.normalize_generated(entries)
        sources = {
            "/usr/lib/dracut/modules.d/99shutdown/shutdown.sh": "shutdown",
            "/usr/lib/dracut/modules.d/99base/dracut-lib.sh": "lib/dracut-lib.sh",
            "/usr/lib/dracut/modules.d/99base/dracut-dev-lib.sh": "lib/dracut-dev-lib.sh",
            "/usr/lib/dracut/modules.d/90dm/dm-shutdown.sh": "var/lib/dracut/hooks/shutdown/25-dm-shutdown.sh",
        }
        hashes = {src: b.digest(normalized[dst].data) for src, dst in sources.items()}
        info = type("Info", (), {"st_uid": 0, "st_mode": stat.S_IFREG | 0o4755})()
        with patch.object(Path, "stat", return_value=info):
            with patch.object(Path, "read_bytes", return_value=inert_elf()):
                copied = b.verify_installed_bytes(normalized, hashes)
                self.assertEqual(copied["/usr/bin/mount"], b.digest(inert_elf()))
            def changed_mount(path):
                return inert_elf() + b"changed" if path == Path("/usr/bin/mount") else inert_elf()
            with patch.object(Path, "read_bytes", changed_mount):
                with self.assertRaisesRegex(b.BuildError, "differs from installed source: usr/bin/mount"):
                    b.verify_installed_bytes(normalized, hashes)

    def test_nonprivileged_mount_is_unchanged(self):
        entry = regular("usr/bin/mount", inert_elf(), 0o755)
        result = b.normalize_generated({entry.name: entry})
        self.assertEqual(result[entry.name], entry)


class InvocationTests(unittest.TestCase):
    def test_environment_is_not_inherited(self):
        with patch.dict("os.environ", {"initdir": "/secret-root", "force_add_dracutmodules": "crypt", "BASH_ENV": "/bad", "LD_PRELOAD": "/bad"}):
            env = b.clean_env(Path("/run/test"))
        self.assertEqual(set(env), {"PATH", "LC_ALL", "LANG", "HOME", "TMPDIR"})

    def test_kernel_name_is_not_interpreted_as_a_dracut_option(self):
        with tempfile.TemporaryDirectory() as directory:
            args = b.argparse.Namespace(kernel='-v', work=directory,
                                        output=directory + '/payload', manifest=directory + '/manifest')
            with patch.object(os, 'geteuid', return_value=0), patch.object(os, 'umask'), \
                    patch.object(b.resource, 'setrlimit'), patch.object(b, 'check_workdir'), \
                    patch.object(b, 'command', return_value='unsupported dracut') as command:
                with self.assertRaisesRegex(b.BuildError, 'Invalid kernel version'):
                    b.build(args)
                command.assert_not_called()
                for kernel in ('6.18.64-1.qubes.fc41.x86_64', '_custom', '+custom'):
                    with self.subTest(kernel=kernel):
                        command.reset_mock()
                        args.kernel = kernel
                        with self.assertRaisesRegex(b.BuildError, 'dracut 103'):
                            b.build(args)
                        self.assertEqual(command.call_args.args[0], ['/usr/bin/dracut', '--version'])

    def test_explicit_modules_and_no_host_configuration(self):
        argv = b.dracut_argv(Path("/run/test"), Path("/run/test/raw.cpio"), "6.18.62", ["/usr/lib64/ossl-modules/legacy.so"])
        self.assertEqual(argv[argv.index("--conf") + 1], "/dev/null")
        self.assertEqual(argv[argv.index("--modules") + 1], "base shutdown dm")
        for flag in ("--no-hostonly", "--no-hostonly-cmdline", "--no-hostonly-default-device", "--no-kernel", "--no-early-microcode", "--nohardlink", "--no-compress"):
            self.assertIn(flag, argv)
        self.assertNotIn("--fstab", argv)
        self.assertNotIn("--force", argv)

    def test_elf_nonelf_and_invalid_headers(self):
        self.assertEqual(b.elf_dependencies(b"#!/bin/sh\n"), (None, [], []))
        with self.assertRaises(b.BuildError):
            b.elf_dependencies(b"\x7fELF")

    def test_elf_interpreter_is_checked_without_execution(self):
        blob = bytearray(150)
        blob[:6] = b"\x7fELF\x02\x01"
        struct.pack_into("<H", blob, 18, 62)
        struct.pack_into("<Q", blob, 32, 64)
        struct.pack_into("<HH", blob, 54, 56, 1)
        path = b"/lib64/ld.so\0"
        struct.pack_into("<IIQQQQQQ", blob, 64, 3, 0, 120, 0, 0, len(path), len(path), 1)
        blob[120:120 + len(path)] = path
        self.assertEqual(b.elf_dependencies(bytes(blob)), ("/lib64/ld.so", [], []))
        entries = minimal()
        entries["usr/bin/cat"] = regular("usr/bin/cat", bytes(blob))
        with self.assertRaises(b.BuildError):
            b.validate_payload(entries)

    def test_resolved_elf_interpreter_needs_execute_permission_but_library_does_not(self):
        entries = minimal()
        executable = shared_elf("private.so", interp="/usr/lib64/loader-link")
        entries["bin/sh"] = regular("bin/sh", executable)
        entries["usr/lib64/private.so"] = regular("usr/lib64/private.so", shared_elf(), 0o644)
        entries["usr/lib64/loader-link"] = b.Entry("usr/lib64/loader-link", stat.S_IFLNK | 0o777, b"ld.so")
        for mode in (0o644, 0o755):
            entries["usr/lib64/ld.so"] = regular("usr/lib64/ld.so", shared_elf(), mode)
            with self.subTest(mode=oct(mode)):
                archive = b.parse_newc(b.pack_newc(entries))
                if mode == 0o644:
                    with self.assertRaises(b.BuildError):
                        b.validate_payload(archive)
                else:
                    b.validate_payload(archive)

    def test_elf_interpreter_requires_a_loadable_elf(self):
        entries = minimal()
        entries["usr/bin/cat"] = regular("usr/bin/cat", shared_elf(interp="/usr/lib64/ld.so"))
        for content in (b"plain text", inert_elf()):
            entries["usr/lib64/ld.so"] = regular("usr/lib64/ld.so", content)
            with self.subTest(content=content[:8]), self.assertRaises(b.BuildError):
                b.validate_payload(entries)

    def test_missing_runpath_before_dotdot_does_not_mask_valid_standard_library(self):
        entries = minimal()
        entries["usr/bin/cat"] = regular("usr/bin/cat", shared_elf("private.so", "$ORIGIN/missing/.."))
        entries["usr/bin/private.so"] = regular("usr/bin/private.so", b"invalid ELF", 0o644)
        entries["usr/lib64/private.so"] = regular("usr/lib64/private.so", shared_elf(), 0o644)
        b.validate_payload(entries)
        del entries["usr/lib64/private.so"]
        with self.assertRaises(b.BuildError):
            b.validate_payload(entries)

    def test_cache_only_library_reports_the_supported_search_contract(self):
        entries = minimal()
        entries["usr/bin/cat"] = regular("usr/bin/cat", shared_elf("private.so"))
        entries["usr/private/private.so"] = regular("usr/private/private.so", shared_elf(), 0o644)
        # One x86-64 glibc cache entry mapping the soname to this exact path.
        soname, path = b"private.so\0", b"/usr/private/private.so\0"
        cache = (b"glibc-ld.so.cache1.1" + struct.pack("<IIB3xI3I", 1, len(soname + path), 2, 0, 0, 0, 0)
                 + struct.pack("<iIIIQ", 0x303, 72, 72 + len(soname), 0, 0) + soname + path)
        entries["etc/ld.so.cache"] = regular("etc/ld.so.cache", cache, 0o644)
        with self.assertRaisesRegex(b.BuildError, r"private\.so.*ld\.so\.cache"):
            b.validate_payload(entries)

    def test_elf_private_library_runpath(self):
        blob = shared_elf("private.so", "$ORIGIN/../private")
        self.assertEqual(b.elf_dependencies(blob), (None, ["private.so"], ["$ORIGIN/../private"]))
        entries = minimal()
        entries["usr/bin/cat"] = regular("usr/bin/cat", blob)
        entries["usr/private"] = b.Entry("usr/private", stat.S_IFDIR | 0o755)
        entries["usr/private/private.so"] = regular("usr/private/private.so", shared_elf(), 0o644)
        b.validate_payload(entries)
        del entries["usr/private/private.so"]
        with self.assertRaises(b.BuildError):
            b.validate_payload(entries)

    def test_elf_needed_requires_compatible_shared_object_in_each_search_path(self):
        wrong_type = bytearray(shared_elf())
        struct.pack_into("<H", wrong_type, 16, 2)  # ET_EXEC, not ET_DYN
        wrong_machine = bytearray(shared_elf())
        struct.pack_into("<H", wrong_machine, 18, 183)  # AArch64
        wrong_class = bytearray(shared_elf())
        wrong_class[4] = 1  # ELF32
        variants = (b"dummy library", b"", b"#!/bin/sh\nexit 0\n", b"\x7fELF",
                    bytes(wrong_type), bytes(wrong_machine), bytes(wrong_class))
        for directory in ("usr/lib64", "lib64", "usr/lib", "lib", "usr/private"):
            for content in variants:
                entries = minimal()
                entries["usr/bin/cat"] = regular("usr/bin/cat", shared_elf("private.so", "$ORIGIN/../private"))
                entries[directory] = b.Entry(directory, stat.S_IFDIR | 0o755)
                name = directory + "/private.so"
                entries[name] = regular(name, content, 0o644)
                with self.subTest(directory=directory, content=content[:20]), self.assertRaises(b.BuildError):
                    b.validate_payload(entries)

    def test_elf_needed_accepts_shared_object_and_symlink_in_standard_path(self):
        entries = minimal()
        entries["usr/bin/cat"] = regular("usr/bin/cat", shared_elf("private.so"))
        entries["usr/lib64"] = b.Entry("usr/lib64", stat.S_IFDIR | 0o755)
        entries["usr/lib64/private.so.1"] = regular("usr/lib64/private.so.1", shared_elf(), 0o644)
        entries["usr/lib64/private.so"] = b.Entry("usr/lib64/private.so", stat.S_IFLNK | 0o777, b"private.so.1")
        b.validate_payload(b.parse_newc(b.pack_newc(entries)))

    def test_elf_needed_selects_runpath_before_standard_collision(self):
        for private_content, standard_content, accepted in (
                (b"not a shared library", shared_elf(), False),
                (shared_elf(), b"not a shared library", True)):
            entries = minimal()
            entries["usr/bin/cat"] = regular("usr/bin/cat", shared_elf("private.so", "$ORIGIN/../private"))
            for directory, content in (("usr/private", private_content), ("usr/lib64", standard_content)):
                entries[directory] = b.Entry(directory, stat.S_IFDIR | 0o755)
                name = directory + "/private.so"
                entries[name] = regular(name, content, 0o644)
            with self.subTest(accepted=accepted):
                if accepted:
                    b.validate_payload(entries)
                else:
                    with self.assertRaises(b.BuildError):
                        b.validate_payload(entries)

    def test_elf_needed_rejects_unloadable_dynamic_objects_and_pie(self):
        header_only = bytearray(shared_elf()[:64])
        struct.pack_into("<H", header_only, 56, 0)
        no_load = bytearray(shared_elf())
        struct.pack_into("<I", no_load, 64, 0)
        undersized_load = bytearray(shared_elf())
        struct.pack_into("<Q", undersized_load, 64 + 40, 0)
        no_dynamic = bytearray(shared_elf())
        struct.pack_into("<I", no_dynamic, 120, 0)
        unmapped_dynamic = bytearray(shared_elf())
        struct.pack_into("<Q", unmapped_dynamic, 120 + 16, 0x2000)
        mismapped_dynamic = bytearray(shared_elf())
        struct.pack_into("<Q", mismapped_dynamic, 120 + 16, 0x1110)
        empty_dynamic = bytearray(shared_elf())
        struct.pack_into("<Q", empty_dynamic, 120 + 32, 0)
        unterminated_dynamic = bytearray(shared_elf())
        struct.pack_into("<qQ", unterminated_dynamic, 256 + 32, 21, 0)
        duplicate_dynamic = bytearray(shared_elf())
        struct.pack_into("<H", duplicate_dynamic, 56, 3)
        duplicate_dynamic[176:232] = duplicate_dynamic[120:176]
        variants = (header_only, no_load, undersized_load, no_dynamic, unmapped_dynamic,
                    mismapped_dynamic, empty_dynamic, unterminated_dynamic,
                    duplicate_dynamic, shared_elf(flags_1=0x08000000))
        for number, content in enumerate(variants):
            entries = minimal()
            entries["usr/bin/cat"] = regular("usr/bin/cat", shared_elf("private.so"))
            entries["usr/lib64"] = b.Entry("usr/lib64", stat.S_IFDIR | 0o755)
            entries["usr/lib64/private.so"] = regular("usr/lib64/private.so", bytes(content), 0o644)
            with self.subTest(number=number), self.assertRaises(b.BuildError):
                b.validate_payload(entries)

    def test_elf_needed_accepts_dual_purpose_shared_library_with_interpreter(self):
        entries = minimal()
        entries["usr/bin/cat"] = regular("usr/bin/cat", shared_elf("private.so"))
        entries["usr/lib64"] = b.Entry("usr/lib64", stat.S_IFDIR | 0o755)
        entries["usr/lib64/private.so"] = regular("usr/lib64/private.so", shared_elf(interp="/usr/lib64/ld.so"))
        entries["usr/lib64/ld.so"] = regular("usr/lib64/ld.so", shared_elf())
        b.validate_payload(entries)

    def check_direct_dracut_cleanup(self, cancellation):
        # Wait for the worker independently of the short timeout under test.
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "ready"
            worker = ("import os,sys,time; from pathlib import Path; "
                      "Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(20)")
            leader = ("import subprocess,sys; "
                      "subprocess.run([sys.executable, '-c', sys.argv[1], sys.argv[2]])")
            argv = [sys.executable, "-c", leader, worker, str(marker)]
            popen = subprocess.Popen
            pidfd = None
            signal_deferred = False
            def ready_popen(*args, **kwargs):
                nonlocal pidfd, signal_deferred
                self.assertTrue(kwargs.get("start_new_session"), "fixture needs a dedicated process group")
                proc = popen(*args, **kwargs)
                try:
                    deadline = time.monotonic() + 5
                    while not marker.exists() or not marker.read_text():
                        if time.monotonic() >= deadline:
                            self.fail("inert worker did not become ready")
                        time.sleep(.005)
                    pidfd = os.pidfd_open(int(marker.read_text()))
                    if cancellation == signal.SIGTERM:
                        os.kill(os.getpid(), cancellation)  # Before Popen returns to the builder.
                        signal_deferred = True
                except BaseException:
                    # The leader stays waitable until the whole fixture group
                    # is signalled, including when pidfd_open itself fails.
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    finally:
                        proc.wait(timeout=5)
                    raise
                return proc
            waitid = os.waitid
            def waiting(*args):
                status = waitid(*args)
                if cancellation == signal.SIGINT:
                    os.kill(os.getpid(), cancellation)  # During the observation loop.
                return status
            # A missing production handler must fail an assertion, not kill
            # the unittest runner. The builder should restore this disposition.
            if cancellation:
                previous = signal.signal(cancellation, signal.SIG_IGN)
            try:
                with patch.object(subprocess, "Popen", ready_popen), patch.object(os, "waitid", waiting):
                    if cancellation:
                        with self.assertRaisesRegex(b.BuildError, cancellation.name):
                            b.run_dracut(argv, b.clean_env(tmp), timeout=.2)
                        if cancellation == signal.SIGTERM:
                            self.assertTrue(signal_deferred, "handler raised before the builder owned the child")
                        self.assertEqual(signal.getsignal(cancellation), signal.SIG_IGN)
                    else:
                        with self.assertRaises(subprocess.TimeoutExpired):
                            b.run_dracut(argv, b.clean_env(tmp), timeout=.05)
                self.assertIsNotNone(pidfd)
                poller = select.poll()
                poller.register(pidfd, select.POLLIN)
                self.assertTrue(poller.poll(1000), "worker still active after reported timeout")
            finally:
                if cancellation:
                    signal.signal(cancellation, previous)
                if pidfd is not None:
                    try:
                        signal.pidfd_send_signal(pidfd, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    os.close(pidfd)

    def test_direct_dracut_stops_nested_worker_on_timeout_or_cancellation(self):
        for cancellation in (None, signal.SIGTERM, signal.SIGINT):
            with self.subTest(cancellation=cancellation):
                self.check_direct_dracut_cleanup(cancellation)

    def test_worker_stops_when_fixture_cannot_acquire_its_pidfd(self):
        pidfd_open = os.pidfd_open
        observer = None
        def fail_setup(pid):
            nonlocal observer
            observer = pidfd_open(pid)
            raise OSError("simulated pidfd failure")
        try:
            with patch.object(os, "pidfd_open", fail_setup), self.assertRaisesRegex(OSError, "simulated pidfd"):
                self.check_direct_dracut_cleanup(None)
            self.assertIsNotNone(observer)
            poller = select.poll()
            poller.register(observer, select.POLLIN)
            self.assertTrue(poller.poll(1000), "worker survived fixture setup failure")
        finally:
            if observer is not None:
                try:
                    signal.pidfd_send_signal(observer, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                os.close(observer)

    def test_host_query_rejects_nonzero_exit_after_valid_output_with_sigchld_ignored(self):
        previous = signal.signal(signal.SIGCHLD, signal.SIG_IGN)
        try:
            argv = [sys.executable, "-c", "print('Disabled'); raise SystemExit(42)"]
            with self.assertRaisesRegex(b.BuildError, "Required command failed"):
                b.command(argv, b.clean_env("/tmp"))
            self.assertEqual(signal.getsignal(signal.SIGCHLD), signal.SIG_IGN)
        finally:
            signal.signal(signal.SIGCHLD, previous)

    def test_supervised_dracut_preserves_exit_status_with_inherited_ignored_sigchld(self):
        previous = signal.signal(signal.SIGCHLD, signal.SIG_IGN)
        try:
            for status in (0, 42):
                argv = [sys.executable, "-c", f"raise SystemExit({status})"]
                with self.subTest(status=status):
                    if status:
                        with self.assertRaises(subprocess.CalledProcessError) as failed:
                            b.run_dracut(argv, b.clean_env("/tmp"), supervised=True)
                        self.assertEqual(failed.exception.returncode, status)
                    else:
                        b.run_dracut(argv, b.clean_env("/tmp"), supervised=True)
                    self.assertEqual(signal.getsignal(signal.SIGCHLD), signal.SIG_IGN)
        finally:
            signal.signal(signal.SIGCHLD, previous)

    def test_direct_dracut_reaps_leader_and_trial_remains_in_outer_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "group"
            script = ("import os,sys; from pathlib import Path; "
                      "Path(sys.argv[1]).write_text(f'{os.getpid()} {os.getpgrp()}')")
            argv = [sys.executable, "-c", script, str(marker)]
            for supervised in (False, True):
                with self.subTest(supervised=supervised):
                    killpg = os.killpg
                    def before_signal(pid, sig):
                        # A successful leader is already a zombie, so this
                        # detects any reap before the last group signal.
                        self.assertIsNotNone(os.waitid(os.P_PID, pid,
                                                       os.WEXITED | os.WNOHANG | os.WNOWAIT))
                        killpg(pid, sig)
                    with patch.object(os, "killpg", side_effect=before_signal) as group_signal:
                        b.run_dracut(argv, b.clean_env(tmp), supervised=supervised)
                    pid, group = map(int, marker.read_text().split())
                    if supervised:
                        group_signal.assert_not_called()
                    else:
                        group_signal.assert_called_once_with(pid, signal.SIGKILL)
                    self.assertEqual(group, os.getpgrp() if supervised else pid)
                    with self.assertRaises(ChildProcessError):
                        os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)

    def test_ram_workdir_rejects_disk_mount_and_accepts_noswap(self):
        info = type("Info", (), {"st_mode": stat.S_IFDIR | 0o700, "st_uid": 0})()
        work = Path("/run/v56-exitrd-build-r3")
        with patch.object(Path, "resolve", lambda self: self), patch.object(Path, "lstat", return_value=info):
            b.check_workdir(work, "10 1 0:10 / /run rw - tmpfs tmpfs rw,noswap\n")
            for line in ("10 1 0:10 / /run rw - tmpfs tmpfs rw\n", "10 1 0:10 / /run rw - ext4 /dev/a rw,noswap\n"):
                with self.assertRaises(b.BuildError):
                    b.check_workdir(work, line)
            lower = "10 1 0:10 / /run rw - tmpfs tmpfs rw,noswap\n"
            for table in (lower.replace("/run rw", "/run ro"),
                          lower.replace("tmpfs rw,", "tmpfs ro,"),
                          lower.replace("/run rw", "/run rw,noswap").replace("tmpfs rw,noswap", "tmpfs rw")):
                with self.subTest(table=table), self.assertRaises(b.BuildError):
                    b.check_workdir(work, table)
            upper = "11 10 8:1 / /run rw - ext4 /dev/a rw\n"
            for table in (lower + upper, upper + lower):
                with self.subTest(table=table), self.assertRaises(b.BuildError):
                    b.check_workdir(work, table)
            # A nested disk mount overrides the acceptable containing tmpfs.
            with self.assertRaises(b.BuildError):
                b.check_workdir(work, "10 1 0:10 / /run rw - tmpfs tmpfs rw,noswap\n11 10 8:1 / /run/v56-exitrd-build-r3 rw - ext4 /dev/a rw\n")


if __name__ == "__main__":
    unittest.main()
