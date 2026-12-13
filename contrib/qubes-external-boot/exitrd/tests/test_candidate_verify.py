"""Inert archives and mocked host commands; no real mounts, headers or shutdown."""

from contextlib import contextmanager
from functools import partial
import importlib.util
import io
import json
import os
from pathlib import Path
import signal
import stat
import struct
import sys
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

if __package__:
    from .test_payload_builder import shared_elf
else:
    from test_payload_builder import shared_elf


ROOT = Path(__file__).resolve().parents[1]


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


v = load('exitrd_candidate_verifier', 'candidate-verify.py')
b = load('candidate_test_payload_builder', 'payload-builder.py')
KERNEL = '6.18.64-1.qubes.fc41.x86_64'
SCRIPTS = {
    'shutdown': '/usr/lib/dracut/modules.d/99shutdown/shutdown.sh',
    'lib/dracut-lib.sh': '/usr/lib/dracut/modules.d/99base/dracut-lib.sh',
    'lib/dracut-dev-lib.sh': '/usr/lib/dracut/modules.d/99base/dracut-dev-lib.sh',
    'var/lib/dracut/hooks/shutdown/25-dm-shutdown.sh': '/usr/lib/dracut/modules.d/90dm/dm-shutdown.sh',
}
PROVIDER = '/usr/lib64/ossl-modules/legacy.so'


def elf():
    # A structurally valid, inert ELF header with no program headers.
    data = bytearray(64)
    data[:6] = b'\x7fELF\x02\x01'
    struct.pack_into('<H', data, 18, 62)
    struct.pack_into('<HH', data, 54, 56, 0)
    return bytes(data)


def regular(name, data, mode=0o755):
    return b.Entry(name, stat.S_IFREG | mode, data)


def outer_entries(public):
    entries = {n: regular(n, data) for n, data in public.items()}
    for n in ('etc/crypttab', 'luks/header.img'):
        entries[n] = regular(n, b'inert private bytes')
    for n in list(entries):
        for parent in Path(n).parents:
            entries[str(parent)] = b.Entry(str(parent), stat.S_IFDIR | 0o755)
    return entries


class Fixture:
    def __init__(self):
        self.entries = {}
        self.sources = {name: b'# reviewed inert source\n' for name in b.SOURCE_FILES}
        self.sources[PROVIDER] = elf()
        self.provider_paths = {PROVIDER: PROVIDER}
        for name in b.REQUIRED:
            self.entries[name] = regular(name, elf())
            self.sources['/' + name] = elf()
        util = 'usr/bin/dracut-util'
        self.entries[util] = regular(util, elf() + b'dracut utility')
        for alias in ('usr/bin/dracut-getarg', 'usr/bin/dracut-getargs'):
            self.entries[alias] = b.Entry(alias, stat.S_IFLNK | 0o777, b'dracut-util')
        self.sources['/usr/lib/dracut/dracut-util'] = self.entries[util].data
        for name, source in SCRIPTS.items():
            data = b'#!/bin/sh\n# inert fixture: ' + name.encode() + b'\n'
            self.entries[name] = regular(name, data)
            self.sources[source] = data
        self.entries['lib/dracut/modules.txt'] = regular('lib/dracut/modules.txt', b'base\nshutdown\ndm\nudev-rules\n', 0o644)
        self.entries[b.EMERGENCY_POLICY] = regular(b.EMERGENCY_POLICY, b.EMERGENCY_CONTENT, 0o600)
        self.entries[PROVIDER.lstrip('/')] = regular(PROVIDER.lstrip('/'), elf())
        self.entries['log'] = b.Entry('log', stat.S_IFDIR | 0o700)
        for name in list(self.entries) + [b.METADATA]:
            for parent in Path(name).parents:
                self.entries.setdefault(str(parent), b.Entry(str(parent), stat.S_IFDIR | 0o755))
        self.metadata = {
            'schema': 1, 'purpose': 'standard-dracut-shutdown-tools-only',
            'kernel': KERNEL, 'dracut': 'dracut 103',
            'packages': ['dracut-103', 'systemd-256.17'], 'modules': sorted(b.MODULES),
            'source_sha256': {name: v.sha256(self.sources[name]) for name in (*b.SOURCE_FILES, PROVIDER)},
            'copied_elf_sha256': {'/' + name: v.sha256(e.data) for name, e in self.entries.items() if e.data.startswith(b'\x7fELF')},
            'normalized_permissions': [], 'standard_systemd_conf_sha256': None,
            'providers': [PROVIDER], 'selinux': 'Disabled',
            'proof_limit': 'Build and static verification only; no shutdown or memory-wipe proof',
        }

        copied = self.metadata['copied_elf_sha256']
        copied['/usr/lib/dracut/dracut-util'] = copied.pop('/usr/bin/dracut-util')

    def packed(self):
        entries = dict(self.entries)
        entries[b.METADATA] = regular(b.METADATA, (json.dumps(self.metadata, sort_keys=True, indent=2) + '\n').encode(), 0o600)
        sums = ''.join(v.sha256(e.data) + '  ' + name + '\n' for name, e in sorted(entries.items()) if stat.S_ISREG(e.mode))
        entries[b.CHECKSUMS] = regular(b.CHECKSUMS, sums.encode(), 0o600)
        return self.repack(entries)

    def repack(self, entries):
        blob = b.pack_newc(entries)
        metadata = dict(self.metadata, archive_sha256=v.sha256(blob), archive_bytes=len(blob),
                        regular_files=sum(stat.S_ISREG(e.mode) for e in entries.values()),
                        checksums_path=b.CHECKSUMS,
                        symlinks={n: e.data.decode('ascii') for n, e in entries.items() if stat.S_ISLNK(e.mode)})
        return blob, json.dumps(metadata).encode(), (v.sha256(blob) + '  payload.cpio\n').encode()

    @contextmanager
    def host(self):
        class FakePath:
            def __init__(self, path): self.path = str(path)
            def stat(self): return SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o755)
            def read_bytes(self): return self_sources[self.path]
            def __str__(self): return self.path
        self_sources = self.sources
        with patch.object(b, 'openssl_provider_paths', return_value=self.provider_paths), patch.object(b, 'Path', FakePath):
            yield

    def verify(self, packed=None):
        with self.host():
            return v.verify_payload(b, *(packed or self.packed()), KERNEL, source_reader=lambda path: self.sources[str(path)])


class OuterArchiveTests(unittest.TestCase):
    def setUp(self):
        self.public = {name: b'inert public bytes' for name in v.MEMBERS}
        self.entries = outer_entries(self.public)

    def audit(self, image):
        with tempfile.TemporaryFile() as f:
            f.write(image)
            f.flush()
            digests, raw_crc = v.scan_outer_inventory(f.fileno())
            v.check_public_bytes(digests, self.public)
            return raw_crc

    def test_raw_early_and_compressed_main(self):
        import bz2, gzip, lzma
        early = b.pack_newc({'early_cpio': regular('early_cpio', b'1')})
        main = b.pack_newc(self.entries)
        for codec in (bytes, gzip.compress, bz2.compress, lzma.compress,
                      lambda s: lzma.compress(s, format=lzma.FORMAT_ALONE)):
            with self.subTest(codec=codec):
                self.audit(early + codec(main))

    def test_zstd_frames_are_consumed_individually(self):
        # A standard zstd frame with a single raw block. No compressor or
        # platform-specific module required to generate the inert test data.
        def frame(data):
            return (b'\x28\xb5\x2f\xfd\xa0' + len(data).to_bytes(4, 'little')
                    + ((len(data) << 3) | 1).to_bytes(3, 'little') + data)
        main = b.pack_newc(self.entries)
        early = b.pack_newc({'early_cpio': regular('early_cpio', b'1')})
        self.audit(frame(early) + frame(main))
        with self.assertRaisesRegex(v.VerifyError, 'Duplicate'):
            self.audit(frame(main) + frame(main))
        # A decoder concatenating bytes without recognizing frame boundaries
        # could accept a CPIO header split between two compression frames.
        with self.assertRaises(v.VerifyError):
            self.audit(frame(main[:32]) + frame(main[32:]))
        for data in (frame(main)[:-2], frame(main) + b'unknown'):
            with self.assertRaises(v.VerifyError):
                self.audit(data)

    @staticmethod
    def lz4_block(data):
        # One LZ4 sequence containing only literals, in a legacy block.
        runs, last = divmod(len(data) - 15, 255)
        encoded = b'\xf0' + b'\xff' * runs + bytes([last]) + data
        return struct.pack('<I', len(encoded)) + encoded

    def test_dracut_legacy_lz4_blocks_and_archive_boundaries(self):
        import gzip
        magic = bytes.fromhex('02 21 4c 18')
        block = self.lz4_block

        main = b.pack_newc(self.entries)
        early = b.pack_newc({'early_cpio': regular('early_cpio', b'1')})
        duplicate = b.pack_newc({v.PAYLOAD: regular(v.PAYLOAD, b'')})
        part = len(main) // 2
        frame = magic + block(main[:part]) + block(main[part:])
        self.audit(early + frame)
        self.audit(magic + block(main[:part]) + magic + block(main[part:]))
        self.audit(frame + bytes(4) + gzip.compress(early))
        with self.assertRaisesRegex(v.VerifyError, 'Duplicate'):
            self.audit(frame + magic + block(duplicate))
        with self.assertRaisesRegex(v.VerifyError, 'Duplicate'):
            self.audit(frame + bytes(4) + gzip.compress(duplicate))
        for bad in (frame[:-1], magic + b'\x08', frame + b'\x01',
                    magic + struct.pack('<I', 20 << 20), magic + block(main)[:-8],
                    magic + struct.pack('<I', 4) + b'\x00' * 4):
            with self.subTest(length=len(bad)), self.assertRaises(v.VerifyError):
                self.audit(bad)
        with patch.object(v, 'MAX_OUTER_BYTES', 300), self.assertRaises(v.VerifyError):
            self.audit(frame)

    def test_final_lz4_needs_a_full_zero_word_before_the_heads_overlay(self):
        main = b.pack_newc(self.entries)
        overlay = b.pack_newc({'handoff': regular('handoff', b'inert')})
        # Vary padding INSIDE the block to exercise the exact source lengths.
        remaining = {0, 509, 510, 511, 508}
        for pad in range(1024):
            image = bytes.fromhex('02 21 4c 18') + self.lz4_block(main + bytes(pad))
            residue = len(image) % 512
            if residue not in remaining:
                continue
            remaining.remove(residue)
            for existing in range(5):
                candidate = image + bytes(existing)
                # Equivalent to Heads' dd bs=512 conv=sync followed by newc.
                copied = candidate + bytes(-len(candidate) % 512)
                with self.subTest(residue=residue, existing=existing):
                    if len(copied) - len(image) < 4:
                        with self.assertRaisesRegex(v.VerifyError, 'padding for the Heads overlay'):
                            self.audit(candidate)
                        with self.assertRaises(v.VerifyError):
                            self.audit(copied + overlay)
                    else:
                        self.audit(candidate)
                        self.audit(copied + overlay)
            if not remaining:
                break
        self.assertFalse(remaining, 'fixture missed a frame boundary')

    def test_duplicate_or_alias_even_in_another_archive(self):
        import gzip
        main = b.pack_newc(self.entries)
        for name in (v.PAYLOAD, './' + v.PAYLOAD, 'usr//lib/v56-exitrd/payload.cpio',
                     'luks/header.img', 'etc/crypttab'):
            extra = b.pack_newc({name: regular(name, b'')})
            trailer = main.index(b'TRAILER!!!\0') - 110
            with self.assertRaisesRegex(v.VerifyError, 'Duplicate'):
                self.audit(main[:trailer] + extra)
            for image in (extra + gzip.compress(main), gzip.compress(main + extra),
                          gzip.compress(main) + gzip.compress(extra), gzip.compress(main) + extra):
                with self.subTest(name=name), self.assertRaises(v.VerifyError):
                    self.audit(image)

    def test_magic_straddles_buffer_and_raw_cpio_needs_alignment(self):
        import gzip, lzma
        main = b.pack_newc(self.entries)
        early = b.pack_newc({'early_cpio': regular('early_cpio', b'1')})
        prefix = early.ljust(v.BLOCK - 4, b'\0')
        for data in (main, gzip.compress(main), lzma.compress(main)):
            self.audit(prefix + data)
        for data in (prefix + b'\0' + main, gzip.compress(b'\0' + main)):
            with self.assertRaisesRegex(v.VerifyError, 'align'):
                self.audit(data)

    def test_identity_types_and_non_directory_ancestors(self):
        for n, item in ((v.PAYLOAD, regular(v.PAYLOAD, b'other public bytes')),
                        (v.PAYLOAD, b.Entry(v.PAYLOAD, stat.S_IFLNK | 0o777, b'elsewhere')),
                        ('usr/lib', b.Entry('usr/lib', stat.S_IFLNK | 0o777, b'elsewhere')),
                        ('alias', b.Entry('alias', stat.S_IFLNK | 0o777, b'usr/lib/v56-exitrd'))):
            entries = dict(self.entries, **{n: item})
            if n == 'alias':
                entries['alias/payload.cpio'] = regular('alias/payload.cpio', b'')
            with self.subTest(name=n), self.assertRaises(v.VerifyError):
                self.audit(b.pack_newc(entries))
        main = b.pack_newc(self.entries)
        start = main.index(v.PAYLOAD.encode() + b'\x00') - 110
        changed = bytearray(main)
        changed[start + 38:start + 46] = b'00000002'
        with self.assertRaises(v.VerifyError):
            self.audit(changed)
        self.audit(b.pack_newc(dict(self.entries, lib=b.Entry('lib', stat.S_IFLNK | 0o777, b'usr/lib'))))
        del self.entries['usr/lib/v56-exitrd']
        with self.assertRaisesRegex(v.VerifyError, 'parent'):
            self.audit(b.pack_newc(self.entries))

    def test_directory_record_ending_in_dot_cannot_create_a_missing_parent(self):
        import gzip
        self.entries.pop('luks')
        for raw in ('luks/.', './luks/./', 'luks//.//'):
            first = b.pack_newc({raw: b.Entry(raw, stat.S_IFDIR | 0o755)})
            for codec in (bytes, gzip.compress):
                with self.subTest(raw=raw, codec=codec), self.assertRaises(v.VerifyError):
                    self.audit(codec(first + b.pack_newc(self.entries)))
        # "." denotes the root already present; a trailing slash alone is
        # valid for mkdir, and GNU cpio commonly emits a leading "./".
        valid = {name: b.Entry(name, stat.S_IFDIR | 0o755) for name in ('./', './luks/')}
        self.audit(b.pack_newc(valid) + b.pack_newc(self.entries))

    def test_ancestor_created_before_its_own_parent_is_unavailable(self):
        misplaced = 'usr/lib/v56-exitrd'
        first = b.pack_newc({misplaced: self.entries.pop(misplaced)})
        with self.assertRaisesRegex(v.VerifyError, 'parent'):
            self.audit(first + b.pack_newc(self.entries))

    def test_truncation_and_unrecognized_tail_or_body_limit(self):
        import gzip
        packed = gzip.compress(b.pack_newc(self.entries))
        for bad in (packed[:-3], packed + b'unrecognized tail', b'070701broken', packed[:9]):
            with self.subTest(size=len(bad)), self.assertRaises(v.VerifyError):
                self.audit(bad)
        with patch.object(v, 'MAX_OUTER_BYTES', 300), self.assertRaises(v.VerifyError):
            self.audit(packed)

    def test_crc_body_is_checked_including_skipped_members(self):
        image = bytearray(b.pack_newc(self.entries))
        end = image.index(b'luks/header.img\0')
        start = end - 110
        image[start:start + 6] = b'070702'
        checksum = sum(self.entries['luks/header.img'].data)
        image[start + 102:end] = f'{checksum:08x}'.encode()
        self.audit(image)
        image[start + 102:end] = b'00000000'
        with self.assertRaisesRegex(v.VerifyError, 'checksum'):
            self.audit(image)

    def test_gnu_crc_symlink_checksum_and_raw_reader_selection(self):
        import gzip
        import subprocess
        entries = outer_entries(self.public)
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            for name, entry in sorted(entries.items()):
                path = root / name
                if stat.S_ISDIR(entry.mode):
                    path.mkdir(parents=True, exist_ok=True)
                else:
                    path.write_bytes(entry.data)
            (root / 'harmless-link').symlink_to('usr')
            names = [name for name in sorted(entries)] + ['harmless-link']
            packed = subprocess.run(['cpio', '--quiet', '-o', '-H', 'crc'], cwd=root,
                                    input=('\n'.join(names) + '\n').encode(),
                                    stdout=subprocess.PIPE, check=True).stdout
        early = b.pack_newc({'early_cpio': regular('early_cpio', b'1')})
        for prefix in (b'', early):
            for raw in (False, True):
                with self.subTest(early=bool(prefix), raw=raw):
                    image = prefix + (packed if raw else gzip.compress(packed))
                    self.assertEqual(self.audit(image), raw)
        # GNU cpio uses zero for links; retain validation for nonzero sums.
        bad = bytearray(packed)
        pos = packed.index(b'harmless-link\0') - 110
        bad[pos + 102:pos + 110] = b'00000001'
        with self.assertRaisesRegex(v.VerifyError, 'checksum'):
            self.audit(bad)


class PayloadVerificationTests(unittest.TestCase):
    def test_complete_inert_payload_matches_installed_scripts_and_elf_bytes(self):
        fixture = Fixture()
        blob, manifest, checksum = fixture.packed()
        digest, count = fixture.verify((blob, manifest, checksum))
        self.assertEqual(digest, v.sha256(blob))
        self.assertGreater(count, len(b.REQUIRED))

    def test_shutdown_policy_reader_must_be_the_installed_dracut_utility(self):
        for alias in ('usr/bin/dracut-getarg', 'usr/bin/dracut-getargs'):
            for target in (None, b'mount', b'missing', b'dracut-util'):
                with self.subTest(alias=alias, target=target):
                    fixture = Fixture()
                    if target is None:
                        del fixture.entries[alias]
                    else:
                        fixture.entries[alias] = b.Entry(alias, stat.S_IFLNK | 0o777, target)
                    if target == b'dracut-util':
                        fixture.verify()
                    else:
                        with self.assertRaises((b.BuildError, v.VerifyError)):
                            fixture.verify()

    def test_shutdown_policy_reader_follows_shutdown_path_order(self):
        for command in ('dracut-getarg', 'dracut-getargs'):
            alias = 'usr/sbin/' + command
            fixture = Fixture()
            for target in (b'../bin/dracut-util', b'../bin/mount'):
                with self.subTest(alias=alias, target=target):
                    fixture.entries[alias] = b.Entry(alias, stat.S_IFLNK | 0o777, target)
                    if target == b'../bin/dracut-util':
                        fixture.verify()
                    else:
                        with self.assertRaises((b.BuildError, v.VerifyError)):
                            fixture.verify()

    def test_both_policy_readers_reject_an_untrusted_multicall_binary(self):
        fixture = Fixture()
        name = 'usr/bin/dracut-util'
        contents = elf() + b'different utility'
        fixture.entries[name] = regular(name, contents)
        fixture.metadata['copied_elf_sha256']['/usr/lib/dracut/dracut-util'] = v.sha256(contents)
        with self.assertRaisesRegex(b.BuildError, 'differs from installed source'):
            fixture.verify()

    def test_shutdown_hook_cleanup_requires_rm(self):
        fixture = Fixture()
        fixture.entries.pop('usr/bin/rm', None)
        fixture.metadata['copied_elf_sha256'].pop('/usr/bin/rm', None)
        for stage, check in [('build', lambda: b.validate_payload(fixture.entries)),
                             ('candidate', fixture.verify)]:
            with self.subTest(stage=stage), self.assertRaisesRegex(b.BuildError, 'usr/bin/rm'):
                check()

    def test_shutdown_ls_is_required_and_follows_shutdown_path(self):
        for case in ('missing', 'shadowed', 'alias', 'non-executable shadow'):
            fixture = Fixture()
            name, shadow = 'usr/bin/ls', 'usr/sbin/ls'
            inventory = fixture.metadata['copied_elf_sha256']
            if case == 'missing':
                fixture.entries.pop(name, None)
                inventory.pop('/' + name, None)
            else:
                # Distinguish the reviewed ls bytes from the other fixture tools.
                data = elf() + b'ls'
                fixture.entries[name] = regular(name, data)
                fixture.sources['/' + name] = data
                inventory['/' + name] = v.sha256(data)
                if case == 'non-executable shadow':
                    fixture.entries[shadow] = regular(shadow, b'ignored by PATH', 0o644)
                else:
                    target = b'../bin/ls' if case == 'alias' else b'../bin/mount'
                    fixture.entries[shadow] = b.Entry(shadow, stat.S_IFLNK | 0o777, target)
            for stage, check in [('build', lambda: b.validate_payload(fixture.entries)),
                                 ('candidate', fixture.verify)]:
                with self.subTest(case=case, stage=stage):
                    if case in ('missing', 'shadowed'):
                        with self.assertRaisesRegex(b.BuildError, 'ls'):
                            check()
                    else:
                        check()

    def test_modified_stock_script_rejected_even_with_recomputed_all_checksums(self):
        fixture = Fixture()
        fixture.entries['shutdown'] = regular('shutdown', b'#!/bin/sh\n# changed\n')
        with self.assertRaises(b.BuildError): fixture.verify()

    def test_modified_required_elf_rejected_even_with_recomputed_all_checksums(self):
        fixture = Fixture()
        name = 'usr/sbin/cryptsetup'
        fixture.entries[name] = regular(name, elf() + b'altered')
        with self.assertRaises(b.BuildError): fixture.verify()

    def test_required_command_alias_must_resolve_to_its_installed_bytes(self):
        for name in b.REQUIRED:
            if name == 'shutdown':  # Covered by the installed dracut script check.
                continue
            fixture = Fixture()
            source = '/' + name
            renamed = name + '.real'
            contents = elf() + source.encode('ascii')
            fixture.sources[source] = fixture.sources['/' + renamed] = contents
            fixture.entries[renamed] = regular(renamed, contents)
            inventory = fixture.metadata['copied_elf_sha256']
            del inventory[source]
            inventory['/' + renamed] = v.sha256(contents)
            fixture.entries[name] = b.Entry(name, stat.S_IFLNK | 0o777, Path(renamed).name.encode('ascii'))
            with self.subTest(command=name, target='installed tool'):
                fixture.verify()
            wrong = '/usr/bin/mount' if name == 'usr/bin/umount' else '/usr/bin/umount'
            fixture.entries[name] = b.Entry(name, stat.S_IFLNK | 0o777,
                                             os.path.relpath(wrong, os.path.dirname(source)).encode('ascii'))
            with self.subTest(command=name, target='wrong tool', stage='build'), fixture.host():
                with self.assertRaises(b.BuildError):
                    b.verify_installed_bytes(fixture.entries, fixture.metadata['source_sha256'], fixture.provider_paths.items())
            with self.subTest(command=name, target='wrong tool', stage='verification'):
                with self.assertRaises(b.BuildError):
                    fixture.verify()

    def test_dracut_shell_and_installed_power_command_aliases_are_accepted(self):
        fixture = Fixture()
        # dracut 103 can create sh -> bash even if the host sh is another shell.
        for command, target in [('bin/sh', 'usr/bin/bash'),
                                ('usr/sbin/poweroff', 'usr/bin/systemctl'),
                                ('usr/sbin/halt', 'usr/bin/systemctl'),
                                ('usr/sbin/reboot', 'usr/bin/systemctl')]:
            data = elf() + target.encode('ascii')
            fixture.sources['/' + target] = data
            if command != 'bin/sh':
                fixture.sources['/' + command] = data
            fixture.entries[target] = regular(target, data)
            relative = os.path.relpath('/' + target, '/' + os.path.dirname(command))
            fixture.entries[command] = b.Entry(command, stat.S_IFLNK | 0o777, relative.encode('ascii'))
            inventory = fixture.metadata['copied_elf_sha256']
            del inventory['/' + command]
            inventory['/' + target] = v.sha256(data)
        fixture.verify()

    def test_interpreter_alias_must_resolve_to_the_host_loader_bytes(self):
        for changed in (False, True):
            with self.subTest(changed=changed):
                f = Fixture()
                tool, alias, loader = "usr/bin/cat", "/usr/lib64/ld-link", "usr/lib64/ld.so"
                executable = shared_elf(interp=alias)
                f.sources["/" + tool] = executable
                f.entries[tool] = regular(tool, executable)
                f.entries[alias.lstrip("/")] = b.Entry(alias.lstrip("/"), stat.S_IFLNK | 0o777, b"ld.so")
                f.sources[alias] = shared_elf()
                archived = f.sources[alias] + (b"other installed ELF" if changed else b"")
                f.entries[loader] = regular(loader, archived)
                f.sources["/" + loader] = archived
                for path in (tool, loader):
                    f.metadata["copied_elf_sha256"]["/" + path] = v.sha256(f.entries[path].data)
                if changed:
                    with self.assertRaises(b.BuildError):
                        f.verify()
                else:
                    f.verify()

    def test_build_rejects_missing_provider_lookup_before_publishing_either_file(self):
        fixture = Fixture()
        raw = dict(fixture.entries)
        del raw[b.EMERGENCY_POLICY]  # added by normalize_generated after dracut.
        del raw[PROVIDER.lstrip('/')]
        target = str(Path(PROVIDER).parent / 'versioned/legacy.so')
        fixture.sources[target] = fixture.sources[PROVIDER]
        raw[target.lstrip('/')] = regular(target.lstrip('/'), fixture.sources[target])
        source_bytes = Path.read_bytes
        source_stat = Path.stat
        source_exists = Path.exists
        def read_bytes(path):
            if str(path) in fixture.sources:
                return fixture.sources[str(path)]
            return source_bytes(path)
        def host_stat(path, *args, **kwargs):
            if str(path) in fixture.sources:
                return SimpleNamespace(st_uid=0, st_mode=stat.S_IFREG | 0o644)
            return source_stat(path, *args, **kwargs)
        def emit_archive(argv, env, **kwargs):
            requested = argv[argv.index('--install') + 1].split()
            self.assertIn(PROVIDER, requested)
            self.assertNotIn(target, requested)
            Path(argv[-2]).write_bytes(b.pack_newc(raw))
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            args = SimpleNamespace(work=work, output=work / 'payload.cpio', manifest=work / 'manifest.json',
                                   kernel=KERNEL, supervised=False)
            with (patch.object(b.os, 'geteuid', return_value=0),
                  patch.object(b.resource, 'setrlimit'), patch.object(b.os, 'umask'),
                  patch.object(b, 'check_workdir'), patch.object(b, 'run_dracut', side_effect=emit_archive),
                  patch.object(b, 'command', side_effect=['dracut 103', 'Disabled', 'dracut-103']),
                  patch.object(Path, 'exists', lambda p: str(p) != '/proc/sys/crypto/fips_enabled' and source_exists(p)),
                  patch.object(Path, 'glob', return_value=()),
                  patch.object(Path, 'is_file', lambda p: str(p) == PROVIDER),
                  patch.object(Path, 'resolve', lambda p, **kw: Path(target) if str(p) == PROVIDER else p),
                  patch.object(Path, 'stat', host_stat), patch.object(Path, 'read_bytes', read_bytes)):
                with self.assertRaisesRegex(b.BuildError, 'legacy.so'):
                    b.build(args)
            self.assertTrue((work / 'builder/raw.cpio').is_file())
            self.assertFalse(args.output.exists())
            self.assertFalse(args.manifest.exists())

    def test_selected_provider_must_resolve_to_regular_installed_bytes(self):
        for replacement in ('missing', 'directory', 'different-target'):
            fixture = Fixture()
            name = PROVIDER.lstrip('/')
            del fixture.metadata['copied_elf_sha256'][PROVIDER]
            if replacement == 'missing':
                del fixture.entries[name]
            elif replacement == 'directory':
                fixture.entries[name] = b.Entry(name, stat.S_IFDIR | 0o755)
            else:
                fixture.sources[PROVIDER] = elf() + b'provider-specific bytes'
                fixture.metadata['source_sha256'][PROVIDER] = v.sha256(fixture.sources[PROVIDER])
                fixture.entries[name] = b.Entry(name, stat.S_IFLNK | 0o777, b'../../sbin/cryptsetup')
            with fixture.host(), self.assertRaises(b.BuildError):
                b.verify_installed_bytes(fixture.entries, fixture.metadata['source_sha256'], fixture.provider_paths.items())
            # Both manifests, all checksums and the ELF inventory agree with
            # the damaged archive; selected providers must be checked separately.
            with self.subTest(replacement=replacement), self.assertRaises((v.VerifyError, b.BuildError)):
                fixture.verify()

    def test_selected_provider_alias_resolves_to_matching_regular_bytes(self):
        fixture = Fixture()
        name = PROVIDER.lstrip('/')
        fixture.entries[name] = b.Entry(name, stat.S_IFLNK | 0o777, b'../../sbin/cryptsetup')
        del fixture.metadata['copied_elf_sha256'][PROVIDER]
        fixture.verify()

    def test_versioned_provider_requires_each_installed_lookup_name_in_payload(self):
        fixture = Fixture()
        target = str(Path(PROVIDER).parent / 'versioned/legacy.so')
        target_name = target.lstrip('/')
        # A merged /usr makes both host spellings refer to the same file.
        alias = PROVIDER.removeprefix('/usr')
        fixture.provider_paths = {PROVIDER: target, alias: target}
        fixture.sources[target] = fixture.sources[alias] = fixture.sources[PROVIDER]
        fixture.metadata['providers'] = [target]
        for field in ('source_sha256', 'copied_elf_sha256'):
            fixture.metadata[field][target] = fixture.metadata[field].pop(PROVIDER)
        del fixture.entries[PROVIDER.lstrip('/')]
        fixture.entries[target_name] = regular(target_name, fixture.sources[target])
        fixture.entries['lib64'] = b.Entry('lib64', stat.S_IFLNK | 0o777, b'usr/lib64')
        with self.assertRaisesRegex(b.BuildError, 'legacy.so'):
            fixture.verify()
        fixture.entries[PROVIDER.lstrip('/')] = b.Entry(PROVIDER.lstrip('/'), stat.S_IFLNK | 0o777, b'versioned/legacy.so')
        fixture.verify()
        del fixture.entries['lib64']
        with self.assertRaisesRegex(b.BuildError, 'legacy.so'):
            fixture.verify()

    def test_provider_discovery_preserves_file_and_directory_aliases(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            modules = root / 'usr/lib64/ossl-modules'
            modules.mkdir(parents=True)
            (root / 'lib64').symlink_to('usr/lib64')
            lookup = modules / 'legacy.so'
            target = modules / 'v2-provider.so'
            target.write_bytes(b'provider fixture')
            lookup.symlink_to(target.name)
            regular_provider = modules / 'fips.so'
            regular_provider.write_bytes(b'another provider fixture')
            with patch.object(b, 'Path', side_effect=lambda base: root / base.lstrip('/')):
                paths = b.openssl_provider_paths()
            self.assertEqual(paths, {
                str(lookup): str(target),
                str(root / 'lib64/ossl-modules/legacy.so'): str(target),
                str(regular_provider): str(regular_provider),
                str(root / 'lib64/ossl-modules/fips.so'): str(regular_provider),
            })

    def test_script_cannot_replace_required_binary(self):
        fixture = Fixture()
        fixture.entries['usr/sbin/cryptsetup'] = regular('usr/sbin/cryptsetup', b'#!/bin/sh\nexit 0\n')
        with self.assertRaisesRegex(v.VerifyError, 'ELF executable'): fixture.verify()

    def test_manifest_stale_kernel_or_hash_or_inventory_rejected(self):
        for key, value in (('kernel', 'other'), ('archive_sha256', '0' * 64),
                           ('archive_bytes', True), ('regular_files', 0), ('symlinks', {'bin/sh': 'bad'})):
            fixture = Fixture()
            blob, metadata, checksum = fixture.packed()
            manifest = json.loads(metadata)
            manifest[key] = value
            with self.subTest(key=key), self.assertRaises(v.VerifyError):
                fixture.verify((blob, json.dumps(manifest).encode(), checksum))

    def test_outer_digest_cannot_reference_another_filename_or_duplicate_entry(self):
        fixture = Fixture()
        blob, metadata, checksum = fixture.packed()
        for bad in (checksum.replace(b'payload.cpio', b'../other'), checksum + checksum, b''):
            with self.subTest(checksum=bad), self.assertRaises(v.VerifyError):
                fixture.verify((blob, metadata, bad))

    def test_checksums_require_complete_exact_coverage(self):
        fixture = Fixture()
        entries = b.parse_newc(fixture.packed()[0])
        original = entries[b.CHECKSUMS].data
        for damaged in (b'', b'\n'.join(original.splitlines()[1:]) + b'\n', original + original):
            entries[b.CHECKSUMS] = regular(b.CHECKSUMS, damaged, 0o600)
            with self.subTest(size=len(damaged)), self.assertRaisesRegex(v.VerifyError, 'checksums'):
                fixture.verify(fixture.repack(entries))

    def test_duplicate_manifest_fields_rejected(self):
        with self.assertRaisesRegex(v.VerifyError, 'Duplicate'):
            v.strict_json(b'{"schema":1,"schema":1}')

    def test_nested_manifest_mismatch_rejected(self):
        fixture = Fixture()
        blob, metadata, checksum = fixture.packed()
        manifest = json.loads(metadata)
        manifest['packages'] = ['different']
        with self.assertRaisesRegex(v.VerifyError, 'disagree'):
            fixture.verify((blob, json.dumps(manifest).encode(), checksum))

    def test_internal_schema_must_match_external_integer_type(self):
        for wrong in (True, 1.0):
            with self.subTest(internal_schema=wrong):
                fixture = Fixture()
                fixture.metadata['schema'] = wrong
                blob, external, checksum = fixture.packed()
                metadata = json.loads(external)
                metadata['schema'] = 1
                with self.assertRaisesRegex(v.VerifyError, 'disagree'):
                    fixture.verify((blob, json.dumps(metadata).encode(), checksum))

    def test_missing_elf_inventory_and_changed_installed_source_rejected(self):
        fixture = Fixture()
        fixture.metadata['copied_elf_sha256'] = {}
        with self.assertRaisesRegex(v.VerifyError, 'ELF inventory'): fixture.verify()
        fixture = Fixture()
        fixture.sources[b.SOURCE_FILES[0]] += b'changed'
        with self.assertRaisesRegex(v.VerifyError, 'source checksum'): fixture.verify()

    def test_unexpected_source_path_never_read(self):
        fixture = Fixture()
        fixture.metadata['source_sha256']['/forbidden/sensitive'] = '0' * 64
        with self.assertRaisesRegex(v.VerifyError, 'source inventory'): fixture.verify()

    def test_sensitive_payload_member_rejected_without_extraction(self):
        fixture = Fixture()
        fixture.entries['secret.key'] = regular('secret.key', b'INERT TEST ONLY')
        with self.assertRaises(b.BuildError): fixture.verify()


class CandidateBoundaryTests(unittest.TestCase):
    def test_opened_source_must_match_the_authorized_symlink_target_before_read(self):
        class NoRead(io.FileIO):
            def read(self, size=-1):
                raise AssertionError('read an unapproved descriptor')

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / 'source'
            target.write_bytes(b'installed bytes')
            alias = target.with_name('alias')
            alias.symlink_to(target.name)
            path_stat = Path.stat

            def installed(path, *, follow_symlinks=True):
                actual = path_stat(path, follow_symlinks=follow_symlinks)
                fields = {k: getattr(actual, k) for k in dir(actual) if k.startswith('st_')}
                fields.update(st_uid=0, st_mode=actual.st_mode & ~0o022)
                return SimpleNamespace(**fields)

            approved = installed(target)
            with patch.object(Path, 'stat', installed), patch.object(os, 'fstat', return_value=approved):
                self.assertEqual(v.trusted_file(alias), b'installed bytes')
                with self.assertRaisesRegex(v.VerifyError, 'Symlink'):
                    v.trusted_file(alias, no_symlink=True)
                for change in ({'st_ino': approved.st_ino + 1}, {'st_uid': 123},
                               {'st_mode': approved.st_mode | 0o020}):
                    opened = SimpleNamespace(**(vars(approved) | change))
                    with self.subTest(change=change), patch.object(os, 'fstat', return_value=opened), \
                            patch.object(os, 'fdopen', NoRead), self.assertRaises(v.VerifyError):
                        v.trusted_file(alias)

    def test_fifo_source_cannot_block_verification(self):
        with tempfile.TemporaryDirectory() as tmp:
            fifo = Path(tmp) / 'hook'
            os.mkfifo(fifo, 0o600)
            lstat = Path.lstat
            def owned(path):
                st = lstat(path)
                return SimpleNamespace(st_mode=st.st_mode & ~0o022, st_uid=0)
            # If a blocking open is attempted the test fails immediately.
            with patch.object(Path, 'lstat', owned), patch.object(v.os, 'open',
                    side_effect=AssertionError('unexpected FIFO open')), self.assertRaisesRegex(
                        v.VerifyError, 'Invalid installed source type'):
                v.trusted_file(fifo)

    def test_installed_regular_file_replaced_with_fifo_is_rejected_at_open(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / 'hook'
            source.write_bytes(b'current hook')
            lstat, openfd = Path.lstat, os.open
            def owned(path):
                st = lstat(path)
                return SimpleNamespace(st_mode=st.st_mode & ~0o022, st_uid=0)
            def change_before_open(path, flags):
                self.assertEqual(flags & (os.O_NONBLOCK | os.O_NOFOLLOW), os.O_NONBLOCK | os.O_NOFOLLOW)
                source.unlink()
                os.mkfifo(source, 0o600)
                return openfd(path, flags)
            with patch.object(Path, 'lstat', owned), patch.object(os, 'open', change_before_open):
                with self.assertRaises(v.VerifyError):
                    v.trusted_file(source)

    @contextmanager
    def isolated_cli_settings(self):
        # main really installs its signal handlers and error boundary. Only
        # irreversible core-limit changes are mocked; reversible settings are
        # restored even when the verifier or an assertion raises.
        previous_mask = os.umask(0o077)
        os.umask(previous_mask)
        previous_bytecode = sys.dont_write_bytecode
        previous_sigchld = signal.getsignal(signal.SIGCHLD)
        try:
            with patch.object(v.resource, 'setrlimit') as setrlimit:
                yield setrlimit
        finally:
            os.umask(previous_mask)
            sys.dont_write_bytecode = previous_bytecode
            signal.signal(signal.SIGCHLD, previous_sigchld)

    @contextmanager
    def observed_children(self, *, on_signal=None):
        """Observe actual reap order without ever signalling a released PID."""
        children, events = [], []
        real_popen, real_waitpid, real_killpg = subprocess.Popen, os.waitpid, os.killpg
        def spawn(*args, **kwargs):
            process = real_popen(*args, **kwargs)
            children.append(process)
            return process
        def waitpid(pid, options):
            result = real_waitpid(pid, options)
            if children and result[0] == children[0].pid:
                events.append('reap')
            return result
        def killpg(pid, signum):
            if children and pid == children[0].pid:
                events.append(('signal', signum))
                if 'reap' in events:
                    return
                if on_signal:
                    on_signal()
            return real_killpg(pid, signum)
        try:
            with patch.object(v.subprocess, 'Popen', side_effect=spawn), \
                    patch.object(v.os, 'waitpid', side_effect=waitpid), \
                    patch.object(v.os, 'killpg', side_effect=killpg):
                yield children, events
        finally:
            for process in children:
                if process.returncode is None:
                    try:
                        os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
                    except ChildProcessError:
                        continue
                    try:
                        real_killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    process.wait(timeout=2)
                process.stdout.close()

    def test_nonzero_exit_signals_before_reap_and_success_never_signals(self):
        for script, succeeds in (('raise SystemExit(7)', False),
                                 ('import os,signal; os.kill(os.getpid(), signal.SIGTERM)', False),
                                 ('print("complete")', True)):
            with self.subTest(script=script), self.observed_children() as (children, events):
                if succeeds:
                    self.assertEqual(v.bounded_command([sys.executable, '-c', script], 64), b'complete\n')
                else:
                    with self.assertRaisesRegex(v.VerifyError, 'could not be read'):
                        v.bounded_command([sys.executable, '-c', script], 64)
                self.assertIsNotNone(children[0].returncode)
                self.assertEqual(events, ['reap'] if succeeds else [('signal', signal.SIGKILL), 'reap'])

    def test_handled_signal_does_not_interrupt_timeout_cleanup(self):
        def interrupted(signum, frame):
            raise v.VerifyError('inert interruption')
        previous = signal.signal(signal.SIGTERM, interrupted)
        try:
            with self.observed_children(on_signal=lambda: os.kill(os.getpid(), signal.SIGTERM)) as (children, events):
                with self.assertRaises(v.VerifyError):
                    v.bounded_command([sys.executable, '-c', 'import time; time.sleep(2)'], 64, timeout=.05)
                self.assertIsNotNone(children[0].returncode, 'handled signal interrupted child cleanup')
                self.assertEqual(events, [('signal', signal.SIGKILL), 'reap'])
        finally:
            signal.signal(signal.SIGTERM, previous)

    def test_second_handled_signal_does_not_interrupt_cancellation_cleanup(self):
        dispatched = []
        def interrupted(signum, frame):
            dispatched.append(signum)
            raise v.VerifyError('inert interruption')
        previous = signal.signal(signal.SIGTERM, interrupted)
        real_select = v.selectors.DefaultSelector.select
        queued = []
        def select_ready(selector, timeout):
            events = real_select(selector, timeout)
            if events and not queued:
                queued.append(True)
                os.kill(os.getpid(), signal.SIGTERM)
            return events
        try:
            with self.observed_children(on_signal=lambda: os.kill(os.getpid(), signal.SIGTERM)) as (children, events), \
                    patch.object(v.selectors.DefaultSelector, 'select', select_ready):
                with self.assertRaises(v.VerifyError):
                    v.bounded_command([sys.executable, '-c', 'import time; print("ready", flush=True); time.sleep(2)'],
                                      64, timeout=3)
                self.assertEqual(dispatched, [signal.SIGTERM, signal.SIGTERM])
                self.assertIsNotNone(children[0].returncode)
                self.assertEqual(events, [('signal', signal.SIGKILL), 'reap'])
        finally:
            signal.signal(signal.SIGTERM, previous)

    def test_signal_after_exit_observation_cleans_before_success_reap(self):
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous)
        real_waitid = os.waitid
        observed = []
        def waitid(*args):
            result = real_waitid(*args)
            if result is not None and not observed:
                observed.append(result)
                os.kill(os.getpid(), signal.SIGINT)
            return result
        with self.observed_children() as (children, events), patch.object(v.os, 'waitid', side_effect=waitid):
            with self.assertRaises(KeyboardInterrupt):
                v.bounded_command([sys.executable, '-c', 'print("complete")'], 64)
            self.assertEqual(len(observed), 1)
            self.assertEqual(observed[0].si_code, os.CLD_EXITED)
            self.assertEqual(observed[0].si_status, 0)
            self.assertEqual(events, [('signal', signal.SIGKILL), 'reap'])
            self.assertIsNotNone(children[0].returncode)

    def test_cli_normalizes_inherited_ignored_sigchld_without_import_side_effect(self):
        harness = '''import importlib.util, signal, sys
spec = importlib.util.spec_from_file_location("candidate_sigchld", sys.argv[1])
v = importlib.util.module_from_spec(spec)
spec.loader.exec_module(v)
assert signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN
real_killpg = v.os.killpg
def owned_killpg(pid, signum):
    # An ignored SIGCHLD lets the kernel reuse the PID after waitid returns.
    if signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN:
        return
    try:
        v.os.waitid(v.os.P_PID, pid, v.os.WEXITED | v.os.WNOWAIT | v.os.WNOHANG)
    except ChildProcessError:
        return
    real_killpg(pid, signum)
v.os.killpg = owned_killpg
def verify(*args):
    assert v.bounded_command([sys.executable, "-c", "print('inert')"], 64) == b"inert\\n"
    return {"status": "verified"}
v.verify_candidate = verify
raise SystemExit(v.main(["--image", "/irrelevant", "--kernel", "inert"]))
'''
        launcher = ('import os,signal,sys; signal.signal(signal.SIGCHLD,signal.SIG_IGN); '
                    'os.execv(sys.executable,[sys.executable,"-I","-B","-c",sys.argv[1],sys.argv[2]])')
        result = subprocess.run([sys.executable, '-I', '-B', '-c', launcher, harness,
                                 str(ROOT / 'candidate-verify.py')], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {'status': 'verified'})

    def test_only_one_allowlisted_member_per_lsinitrd_call(self):
        with patch.object(v, 'bounded_command', return_value=b'public') as command:
            self.assertEqual(v.extract_member(42, v.PAYLOAD), b'public')
        argv = command.call_args.args[0]
        self.assertEqual(argv, ['/usr/bin/lsinitrd', '-f', v.PAYLOAD, '/proc/self/fd/42'])
        self.assertEqual(command.call_args.kwargs['pass_fds'], (42,))
        with patch.object(v, 'bounded_command') as command:
            with self.assertRaises(v.VerifyError): v.extract_member(42, 'luks/header.img')
            command.assert_not_called()

    def test_supervised_lock_requires_expected_inode_and_is_inherited_explicitly(self):
        with tempfile.TemporaryDirectory() as directory:
            lock = Path(directory) / 'lock'
            with lock.open('w') as stream, tempfile.TemporaryFile() as other, \
                    patch.object(v, 'MAINTENANCE_LOCK', lock), patch.object(os, 'getpgrp', return_value=os.getpid()), \
                    patch.object(os, 'getsid', return_value=os.getpid()), self.isolated_cli_settings(), \
                    patch('sys.stderr', new_callable=io.StringIO), patch('sys.stdout', new_callable=io.StringIO), \
                    patch.object(v, 'verify_candidate', return_value={}) as verify:
                args = ['--image', '/irrelevant', '--kernel', KERNEL, '--maintenance-lock-fd']
                for fd, options in ((stream.fileno(), []), (1, ['--supervised']), (other.fileno(), ['--supervised'])):
                    with self.subTest(fd=fd, options=options), self.assertRaises(SystemExit) as failure:
                        v.main([*args, str(fd), *options])
                    self.assertEqual(failure.exception.code, 2)
                verify.assert_not_called()
                os.set_inheritable(stream.fileno(), True)  # as received across exec
                self.assertEqual(v.main([*args, str(stream.fileno()), '--supervised']), 0)
                self.assertFalse(os.get_inheritable(stream.fileno()))
                verify.assert_called_once_with(Path('/irrelevant'), KERNEL, supervised=True,
                                               maintenance_lock_fd=stream.fileno())

    def test_command_output_bounded_timeout_and_nonzero(self):
        # These tiny local commands only emit inert bytes; lsinitrd is not run.
        self.assertEqual(v.bounded_command([sys.executable, '-c', 'print("inert")'], 64), b'inert\n')
        for script, timeout, message in (('print("x" * 100)', 3, 'size limit'),
                                         ('import time; time.sleep(2)', .05, 'timed out'),
                                         ('raise SystemExit(4)', 3, 'could not be read')):
            with self.subTest(script=script), self.assertRaisesRegex(v.VerifyError, message):
                v.bounded_command([sys.executable, '-c', script], 10, timeout=timeout)

    def test_signal_at_spawn_handoff_reaps_the_child(self):
        constructor = subprocess.Popen.__init__.__code__
        previous_trace = sys.gettrace()
        for signum in (signal.SIGINT, signal.SIGTERM):
            started = []
            def interrupted(sig, frame):
                raise v.VerifyError('inert interruption')
            old_handler = signal.signal(signum, interrupted)
            installed = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
            def at_handoff(frame, event, arg):
                if frame.f_code is constructor and event == 'return' and not started:
                    process = frame.f_locals['self']
                    if getattr(process, 'pid', None):
                        started.append(process)
                        os.kill(os.getpid(), signum)
                return at_handoff
            try:
                with self.subTest(signal=signum):
                    try:
                        sys.settrace(at_handoff)
                        with self.assertRaises(v.VerifyError):
                            v.bounded_command([sys.executable, '-c', 'import time; time.sleep(3)'], 64)
                    finally:
                        sys.settrace(previous_trace)
                    self.assertEqual(len(started), 1)
                    self.assertIsNotNone(started[0].returncode,
                                         'verifier did not reap the child before returning')
                    self.assertEqual(installed, {sig: signal.getsignal(sig) for sig in installed})
            finally:
                sys.settrace(previous_trace)
                signal.signal(signum, old_handler)
                for process in started:
                    if process.poll() is None:
                        os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=2)
                    process.stdout.close()

    def test_spawn_preserves_child_signal_mask_and_exec_disposition(self):
        blocked = sorted(int(sig) for sig in signal.pthread_sigmask(signal.SIG_BLOCK, []))
        script = ('import json,signal; print(json.dumps({'
                  '"blocked":sorted(int(s) for s in signal.pthread_sigmask(signal.SIG_BLOCK,[])),'
                  '"term":signal.getsignal(signal.SIGTERM)}))')
        previous = signal.signal(signal.SIGTERM, lambda sig, frame: None)
        try:
            result = json.loads(v.bounded_command([sys.executable, '-c', script], 256))
        finally:
            signal.signal(signal.SIGTERM, previous)
        self.assertEqual(result, {'blocked': blocked, 'term': 0})

    def test_selector_setup_failure_reaps_started_child(self):
        real_popen = subprocess.Popen
        for boundary in ('create', 'register', 'interrupt'):
            started = []
            def spawn(*args, **kwargs):
                process = real_popen(*args, **kwargs)
                started.append(process)
                # Bound even Popen.__exit__'s default wait if cleanup regresses.
                process.wait = partial(process.wait, timeout=5)
                return process
            failure = KeyboardInterrupt if boundary == 'interrupt' else OSError
            with self.subTest(boundary=boundary), patch.object(v.subprocess, 'Popen', side_effect=spawn):
                if boundary == 'create':
                    problem = patch.object(v.selectors, 'DefaultSelector', side_effect=OSError('inert selector failure'))
                else:
                    problem = patch.object(v.selectors.DefaultSelector, 'register', side_effect=failure('inert registration failure'))
                try:
                    with problem, self.assertRaises(failure):
                        v.bounded_command([sys.executable, '-c', 'import signal; signal.pause()'], 64, timeout=5)
                    self.assertEqual(started[0].returncode, -signal.SIGKILL)
                    self.assertTrue(started[0].stdout.closed)
                finally:
                    # Keep regression runs safe even against the unfixed code.
                    for process in started:
                        if process.poll() is None:
                            process.kill()
                        process.wait(timeout=2)
                        process.stdout.close()

    def test_plain_or_nested_mount_is_rejected(self):
        root = '/run/datashur-maint'
        good = '10 1 0:1 / ' + root + ' rw,nosuid,nodev - tmpfs tmpfs rw,noswap\n'
        self.assertEqual(v.mount_at(v.RAM / 'tmp', good)[0], v.RAM)
        nested = good + '11 10 0:2 / ' + root + '/tmp rw - tmpfs tmpfs rw\n'
        self.assertNotEqual(v.mount_at(v.RAM / 'tmp', nested)[0], v.RAM)
        self.assertIn('noswap', v.mount_at(v.RAM, good)[3])
        self.assertNotIn('noswap', v.mount_at(v.RAM, good.replace(',noswap', ''))[3])
        upper = '11 10 8:1 / ' + root + ' rw - ext4 /dev/a rw\n'
        for table in (good + upper, upper + good):
            with self.subTest(table=table), self.assertRaises(v.VerifyError):
                v.mount_at(v.RAM / 'tmp', table)

    def test_candidate_rejects_nonroot_and_wrong_path_before_reading(self):
        with patch.object(v.os, 'geteuid', return_value=1000):
            with self.assertRaisesRegex(v.VerifyError, 'root'):
                v.guard_candidate(v.RAM / ('prova-' + KERNEL + '.img'), KERNEL)
        with patch.object(v.os, 'geteuid', return_value=0):
            for path in (Path('/boot/initramfs-' + KERNEL + '.img'), Path('/tmp/prova-' + KERNEL + '.img')):
                with self.assertRaisesRegex(v.VerifyError, 'named datashur-maint'):
                    v.guard_candidate(path, KERNEL)

    def test_candidate_guard_requires_real_private_file_and_dedicated_noswap_mount(self):
        candidate = v.RAM / ('prova-' + KERNEL + '.img')
        mount = '10 1 0:1 / /run/datashur-maint rw,nodev,nosuid - tmpfs tmpfs rw,noswap\n'
        modes = {v.RAM: stat.S_IFDIR | 0o700, v.RAM / 'tmp': stat.S_IFDIR | 0o700,
                 Path('/run'): stat.S_IFDIR | 0o755, Path('/'): stat.S_IFDIR | 0o755,
                 candidate: stat.S_IFREG | 0o600}
        overrides = {}
        def fake_stat(path):
            fields = dict(st_uid=0, st_mode=modes[path], st_nlink=1, st_size=123)
            fields.update(overrides.get(path, {}))
            return SimpleNamespace(**fields)
        with patch.object(v.os, 'geteuid', return_value=0), patch.object(Path, 'lstat', fake_stat):
            v.guard_candidate(candidate, KERNEL, mount)
            for path, values in ((candidate, {'st_mode': stat.S_IFLNK | 0o777}),
                                  (candidate, {'st_mode': stat.S_IFREG | 0o644}),
                                  (candidate, {'st_nlink': 2}),
                                  (candidate, {'st_uid': 1000}),
                                  (candidate, {'st_size': v.MAX_IMAGE + 1}),
                                  (v.RAM, {'st_mode': stat.S_IFDIR | 0o755}),
                                  (v.RAM / 'tmp', {'st_mode': stat.S_IFLNK | 0o777}),
                                  (Path('/run'), {'st_mode': stat.S_IFDIR | 0o777})):
                overrides[path] = values
                with self.subTest(path=path, values=values), self.assertRaises(v.VerifyError):
                    v.guard_candidate(candidate, KERNEL, mount)
                overrides.clear()
            for bad_mount in (mount.replace(',noswap', ''), mount.replace(' - tmpfs ', ' - ext4 '),
                              mount.replace(' rw,nodev', ' ro,nodev'),
                              mount.replace('tmpfs rw,noswap', 'tmpfs ro,noswap'),
                              mount.replace('rw,nodev', 'rw,nodev,noswap').replace('tmpfs rw,noswap', 'tmpfs rw'),
                              mount + '11 10 0:2 / /run/datashur-maint/tmp rw - tmpfs tmpfs rw,noswap\n',
                              mount + '11 10 0:2 / ' + str(candidate) + ' rw - tmpfs tmpfs rw,noswap\n'):
                with self.subTest(mount=bad_mount), self.assertRaises(v.VerifyError):
                    v.guard_candidate(candidate, KERNEL, bad_mount)

    def test_persistent_swap_refused_before_candidate_open_or_worker(self):
        # Both invocations must enforce the same guard before reading the outer image.
        table = b'Filename Type Size Used Priority\n/tmp/persistent.swap file 4096 0 -2\n'
        for supervised in (False, True):
            with self.subTest(supervised=supervised), patch.object(Path, 'read_bytes', return_value=table), \
                    patch.object(v, 'guard_candidate'), patch.object(v, 'trusted_file', side_effect=AssertionError('reached verifier input with persistent swap')) as load, \
                    patch.object(v.os, 'open') as opened, patch.object(v, 'extract_member') as worker:
                with self.assertRaisesRegex(v.VerifyError, 'swap'):
                    v.verify_candidate(v.RAM / ('prova-' + KERNEL + '.img'), KERNEL, supervised=supervised)
                load.assert_not_called()
                opened.assert_not_called()
                worker.assert_not_called()

    def test_only_memory_backed_zram_is_allowed_as_active_swap(self):
        sysblock = Path('/sys/devices/virtual/block/zram0')
        table = b'Filename Type Size Used Priority\n/dev/zram0 partition 4096 0 -2\n'
        block = SimpleNamespace(st_mode=stat.S_IFBLK, st_rdev=os.makedev(252, 0))
        for backing in (b'none\n', FileNotFoundError(), b'/dev/sda1\n', PermissionError()):
            def read(path):
                if path == Path('/proc/swaps'):
                    return table
                self.assertEqual(path, sysblock / 'backing_dev')
                if isinstance(backing, Exception):
                    raise backing
                return backing
            with self.subTest(backing=backing), patch.object(Path, 'read_bytes', read), \
                    patch.object(Path, 'stat', return_value=block), \
                    patch.object(Path, 'resolve', autospec=True, return_value=sysblock) as resolve:
                if isinstance(backing, FileNotFoundError) or backing == b'none\n':
                    v.check_swap()
                else:
                    with self.assertRaises(v.VerifyError):
                        v.check_swap()
                resolve.assert_called_once_with(Path('/sys/dev/block/252:0'), strict=True)

    def test_candidate_hook_modules_and_drift_checks(self):
        fixture = Fixture()
        blob, metadata, checksum = fixture.packed()
        public = {v.PAYLOAD: blob, v.MANIFEST: metadata, v.PAYLOAD_SUM: checksum,
                  v.HOOK: b'installed boot hook', v.MODULE_LIST: b'base\ndatashur-maint\nv56-exitrd\n'}
        with tempfile.TemporaryFile() as stream:
            outer = b.pack_newc(outer_entries(public))
            stream.write(outer)
            stream.flush()
            info = os.fstat(stream.fileno())
            with patch.object(Path, 'read_bytes', return_value=b'Filename Type Size Used Priority\n'), \
                    patch.object(v, 'guard_candidate', return_value=info), \
                    patch.object(v, 'trusted_file', return_value=b'installed boot hook'), \
                    patch.object(v, 'load_builder', return_value=b), \
                    patch.object(v.os, 'open', side_effect=lambda *args: os.dup(stream.fileno())), \
                    patch.object(v, 'extract_member', side_effect=lambda fd, name, **kw: public[name]), \
                    patch.object(v, 'verify_payload', return_value=(v.sha256(blob), 99)):
                result = v.verify_candidate(v.RAM / ('prova-' + KERNEL + '.img'), KERNEL)
                self.assertEqual(result['image_sha256'], v.sha256(outer))
                # The single-file reader can return exactly those bytes even
                # though a later entry at the same path will replace them.
                stream.write(b.pack_newc({v.PAYLOAD: regular(v.PAYLOAD, b'')}))
                stream.flush()
                with patch.object(v, 'guard_candidate', return_value=os.fstat(stream.fileno())), \
                        self.assertRaisesRegex(v.VerifyError, 'outer'):
                    v.verify_candidate(v.RAM / ('prova-' + KERNEL + '.img'), KERNEL)
                stream.seek(0)
                stream.truncate()
                stream.write(outer)
                stream.flush()
                # Refresh the mocked identity after the deliberate rewrite.
                v.guard_candidate.return_value = os.fstat(stream.fileno())
                for name, value, reason in ((v.HOOK, b'changed hook', 'boot hook'),
                                             (v.MODULE_LIST, b'base\ndatashur-maint\n', 'modules')):
                    previous = public[name]
                    public[name] = value
                    with self.assertRaisesRegex(v.VerifyError, reason):
                        v.verify_candidate(v.RAM / ('prova-' + KERNEL + '.img'), KERNEL)
                    public[name] = previous
                with patch.object(v, 'hash_fd', side_effect=['a' * 64, 'b' * 64]):
                    with self.assertRaisesRegex(v.VerifyError, 'changed during'):
                        v.verify_candidate(v.RAM / ('prova-' + KERNEL + '.img'), KERNEL)

    def test_header_inventory_cli_accepts_an_archive_without_exitrd_and_refuses_ambiguous_entries(self):
        entries = outer_entries({v.MODULE_LIST: b'crypt\nsystemd-cryptsetup\n'})
        valid = b.pack_newc(entries)
        duplicate = b.pack_newc({'luks/header.img': regular('luks/header.img', b'')})
        alias = dict(entries, **{'luks/header.img': b.Entry('luks/header.img', stat.S_IFLNK | 0o777, b'elsewhere')})
        missing = dict(entries)
        del missing[v.MODULE_LIST]
        with tempfile.TemporaryDirectory() as temporary, self.isolated_cli_settings(), \
                patch.object(v, 'check_swap') as swap, \
                patch.object(v, 'guard_candidate', side_effect=lambda image, kernel: image.lstat()) as guard, \
                patch.object(v, 'trusted_file', side_effect=AssertionError('unexpected host dependency')), \
                patch.object(v, 'extract_member', side_effect=AssertionError('unexpected member read')):
            path = Path(temporary) / ('prova-' + KERNEL + '.img')
            path.write_bytes(valid)
            stdout = io.StringIO()
            with patch.object(sys, 'stdout', stdout):
                self.assertEqual(v.main(['--header-inventory', '--kernel', KERNEL, '--image', str(path)]), 0)
            self.assertEqual(json.loads(stdout.getvalue()), {'status': 'header-inventory-checked', 'kernel': KERNEL})
            swap.assert_called_once_with()
            self.assertEqual(guard.call_count, 2)
            for name, data, reason in [('duplicate', valid + duplicate, 'Duplicate'),
                                       ('alias', b.pack_newc(alias), 'nonregular'),
                                       ('missing modules', b.pack_newc(missing), 'Missing'),
                                       ('truncated', valid[:len(valid) // 2], 'Truncated')]:
                with self.subTest(case=name), self.assertRaisesRegex(v.VerifyError, reason):
                    path.write_bytes(data)
                    v.verify_candidate(path, KERNEL, header_inventory=True)
            path.write_bytes(valid)
            with patch.object(v, 'hash_fd', side_effect=['a' * 64, 'b' * 64]), \
                    self.assertRaisesRegex(v.VerifyError, 'changed during'):
                v.verify_candidate(path, KERNEL, header_inventory=True)

    def test_errors_never_echo_archive_controlled_exception_text(self):
        with self.isolated_cli_settings(), \
                patch.object(v, 'verify_candidate', side_effect=b.BuildError('INERT-SECRET-MARKER')), \
                patch('sys.stderr', new_callable=io.StringIO) as stderr, \
                patch('sys.stdout', new_callable=io.StringIO) as stdout:
            self.assertEqual(v.main(['--image', '/irrelevant', '--kernel', KERNEL]), 1)
            self.assertNotIn('INERT-SECRET-MARKER', stderr.getvalue())
            self.assertEqual(stdout.getvalue(), '')

    def test_cli_fixture_restores_process_settings_even_on_error(self):
        previous_umask = os.umask(0o022)
        previous_bytecode = sys.dont_write_bytecode
        limits = v.resource.getrlimit(v.resource.RLIMIT_CORE)
        try:
            sys.dont_write_bytecode = False
            with self.isolated_cli_settings() as setrlimit, \
                    patch.object(v, 'verify_candidate', side_effect=RuntimeError('inert error')), \
                    patch('sys.stderr', new_callable=io.StringIO):
                self.assertEqual(v.main(['--image', '/irrelevant', '--kernel', KERNEL]), 1)
                setrlimit.assert_called_once_with(v.resource.RLIMIT_CORE, (0, 0))
            self.assertEqual(os.umask(0o022), 0o022)
            self.assertFalse(sys.dont_write_bytecode)
            self.assertEqual(v.resource.getrlimit(v.resource.RLIMIT_CORE), limits)
        finally:
            os.umask(previous_umask)
            sys.dont_write_bytecode = previous_bytecode

    def test_interruption_unwinds_and_restores_signal_handlers(self):
        previous = signal.getsignal(signal.SIGTERM)
        def interrupted(*args):
            signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
        with self.isolated_cli_settings(), patch.object(v, 'verify_candidate', side_effect=interrupted), \
                patch('sys.stderr', new_callable=io.StringIO) as stderr:
            self.assertEqual(v.main(['--image', '/irrelevant', '--kernel', KERNEL]), 1)
            self.assertIn('verification interrupted', stderr.getvalue())
        self.assertIs(signal.getsignal(signal.SIGTERM), previous)


if __name__ == '__main__':
    unittest.main()
