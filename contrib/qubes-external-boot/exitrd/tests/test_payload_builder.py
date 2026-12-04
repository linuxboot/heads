"""Pure tests: no dracut execution, mounts, block devices or root required."""
import importlib.util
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


def minimal():
    entries = {".": b.Entry(".", stat.S_IFDIR | 0o755)}
    files = set(b.REQUIRED) | {"lib/dracut-lib.sh", "lib/dracut-dev-lib.sh", "lib/dracut/modules.txt", "var/lib/dracut/hooks/shutdown/25-dm-shutdown.sh", b.EMERGENCY_POLICY}
    for name in files:
        for parent in Path(name).parents:
            if str(parent) != ".":
                entries[str(parent)] = b.Entry(str(parent), stat.S_IFDIR | 0o755)
        entries[name] = regular(name)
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

    def test_path_traversal_rejected(self):
        for name in ("../secret", "/root/key", "usr/../root/key", "etc//test", "etc/a\nb", "etc/a\\b"):
            with self.subTest(name=name), self.assertRaises(b.BuildError):
                b.canonical_name(name)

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

    def test_symlinks_resolve_inside_archive(self):
        entries = minimal()
        entries["usr/bin/bash"] = regular("usr/bin/bash")
        entries["bin/sh"] = b.Entry("bin/sh", stat.S_IFLNK | 0o777, b"../usr/bin/bash")
        self.assertEqual(b.resolve_entry(entries, "bin/sh"), "usr/bin/bash")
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
            with patch.object(Path, "read_bytes", return_value=inert_elf() + b"changed"):
                with self.assertRaisesRegex(b.BuildError, "differs from installed source"):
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

    def test_elf_private_library_runpath(self):
        blob = bytearray(512)
        blob[:6] = b"\x7fELF\x02\x01"
        struct.pack_into("<H", blob, 18, 62)
        struct.pack_into("<Q", blob, 32, 64)
        struct.pack_into("<HH", blob, 54, 56, 2)
        struct.pack_into("<IIQQQQQQ", blob, 64, 1, 0, 0, 0x1000, 0, len(blob), len(blob), 1)
        struct.pack_into("<IIQQQQQQ", blob, 120, 2, 0, 256, 0x1100, 0, 80, 80, 1)
        strings = b"\0private.so\0$ORIGIN/../private\0"
        blob[400:400 + len(strings)] = strings
        for index, item in enumerate(((1, 1), (5, 0x1190), (10, len(strings)), (29, 12), (0, 0))):
            struct.pack_into("<qQ", blob, 256 + 16 * index, *item)
        self.assertEqual(b.elf_dependencies(bytes(blob)), (None, ["private.so"], ["$ORIGIN/../private"]))
        entries = minimal()
        entries["usr/bin/cat"] = regular("usr/bin/cat", bytes(blob))
        entries["usr/private"] = b.Entry("usr/private", stat.S_IFDIR | 0o755)
        entries["usr/private/private.so"] = regular("usr/private/private.so", b"dummy library")
        b.validate_payload(entries)
        del entries["usr/private/private.so"]
        with self.assertRaises(b.BuildError):
            b.validate_payload(entries)

    def test_ram_workdir_rejects_disk_mount_and_accepts_noswap(self):
        info = type("Info", (), {"st_mode": stat.S_IFDIR | 0o700, "st_uid": 0})()
        work = Path("/run/v56-exitrd-build-r3")
        with patch.object(Path, "resolve", lambda self: self), patch.object(Path, "lstat", return_value=info):
            b.check_workdir(work, "10 1 0:10 / /run rw - tmpfs tmpfs rw,noswap\n")
            for line in ("10 1 0:10 / /run rw - tmpfs tmpfs rw\n", "10 1 0:10 / /run rw - ext4 /dev/a rw,noswap\n"):
                with self.assertRaises(b.BuildError):
                    b.check_workdir(work, line)
            # A nested disk mount overrides the acceptable containing tmpfs.
            with self.assertRaises(b.BuildError):
                b.check_workdir(work, "10 1 0:10 / /run rw - tmpfs tmpfs rw,noswap\n11 10 8:1 / /run/v56-exitrd-build-r3 rw - ext4 /dev/a rw\n")


if __name__ == "__main__":
    unittest.main()
