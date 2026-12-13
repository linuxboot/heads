"""GNU cpio interoperability on inert private temporary files; no privileges."""
import importlib.util
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest

SOURCE = Path(__file__).resolve().parents[1] / 'payload-builder.py'
spec = importlib.util.spec_from_file_location('exitrd_builder_interop', SOURCE)
b = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = b
spec.loader.exec_module(b)


def find_gnu_cpio():
    executable = shutil.which('cpio')
    if executable:
        executable = os.path.abspath(executable)
        try:
            version = subprocess.run([executable, '--version'], stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return None
        if version.returncode == 0 and b'GNU cpio' in version.stdout:
            return executable
    return None


GNU_CPIO = find_gnu_cpio()


class CpioInteropTest(unittest.TestCase):
    @unittest.skipUnless(GNU_CPIO, 'GNU cpio not available locally')
    def test_normalized_mount_permissions_extract_without_setuid(self):
        entries = {'.': b.Entry('.', stat.S_IFDIR | 0o700),
                   'usr': b.Entry('usr', stat.S_IFDIR | 0o755),
                   'usr/bin': b.Entry('usr/bin', stat.S_IFDIR | 0o755)}
        for name in ('usr/bin/mount', 'usr/bin/umount'):
            entries[name] = b.Entry(name, stat.S_IFREG | 0o4755, b'\x7fELF-inert-never-executed')
        raw = b.pack_newc(entries)
        normalized = b.normalize_generated(b.parse_newc(raw, allow_generated_setuid=True))
        archive = b.pack_newc(normalized)
        b.parse_newc(archive)  # Final archive still passes the strict reader.
        with tempfile.TemporaryDirectory() as tmp:
            extracted = subprocess.run([GNU_CPIO, '--quiet', '-id', '--no-preserve-owner', '--no-absolute-filenames'],
                                       input=archive, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       cwd=tmp, timeout=10)
            self.assertEqual(extracted.returncode, 0, extracted.stderr)
            for name in ('usr/bin/mount', 'usr/bin/umount'):
                path = Path(tmp) / name
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o755)
                self.assertEqual(path.read_bytes(), entries[name].data)

    @unittest.skipUnless(GNU_CPIO, 'GNU cpio not available locally')
    def test_generated_archive_lists_and_extracts_with_gnu_cpio(self):
        entries = {
            '.': b.Entry('.', stat.S_IFDIR | 0o700),
            'data': b.Entry('data', stat.S_IFDIR | 0o700),
            'data/inert.txt': b.Entry('data/inert.txt', stat.S_IFREG | 0o600, b'inert\0binary\n'),
            'link': b.Entry('link', stat.S_IFLNK | 0o777, b'data/inert.txt'),
        }
        archive = b.pack_newc(entries)
        with tempfile.TemporaryDirectory() as tmp:
            listed = subprocess.run([GNU_CPIO, '--quiet', '-it'], input=archive,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=tmp, timeout=10)
            self.assertEqual(listed.returncode, 0, listed.stderr)
            self.assertEqual(set(listed.stdout.decode().splitlines()), set(entries))
            extracted = subprocess.run([GNU_CPIO, '--quiet', '-id', '--no-preserve-owner', '--no-absolute-filenames'],
                                       input=archive, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                       cwd=tmp, timeout=10)
            self.assertEqual(extracted.returncode, 0, extracted.stderr)
            self.assertEqual((Path(tmp) / 'data/inert.txt').read_bytes(), b'inert\0binary\n')
            self.assertEqual(os.readlink(Path(tmp) / 'link'), 'data/inert.txt')
            self.assertEqual(stat.S_IMODE((Path(tmp) / 'data/inert.txt').stat().st_mode), 0o600)


if __name__ == '__main__':
    unittest.main()
