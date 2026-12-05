"""Abrupt publication failures use real files and isolated child processes."""
import contextlib
import errno
import importlib.util
import io
import os
from pathlib import Path
import signal
import stat
import tempfile
import unittest
from unittest import mock

BASE = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('publication_under_test', BASE / 'integrate.py')
M = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(M)


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='exitrd-publication-inert-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        for name, value in {'LIB': self.root / 'lib', 'MOD': self.root / 'mod',
                            'AUTO': self.root / 'auto',
                            'FILES': {n: '# inert ' + n for n in (
                                'payload-builder.py', 'candidate-verify.py', 'header-verify.sh',
                                'stage-exitrd.sh', 'module-setup.sh')}}.items():
            self.stack.enter_context(mock.patch.object(M, name, value))
        self.stack.enter_context(mock.patch.object(M, 'trusted_parents'))
        self.stack.enter_context(mock.patch.object(M, 'trusted_bytes', side_effect=lambda p: p.read_bytes()))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))

    def kill_install_at(self, boundary):
        pid = os.fork()
        if pid == 0:
            try:
                if boundary == 'staged':
                    real_fsync = os.fsync
                    def crash_after_file_sync(fd):
                        real_fsync(fd)
                        if stat.S_ISREG(os.fstat(fd).st_mode):
                            os.kill(os.getpid(), signal.SIGKILL)
                    M.os.fsync = crash_after_file_sync
                else:
                    # Inject immediately after the real publication syscall,
                    # using the old link boundary for the pre-fix regression.
                    owner = M if hasattr(M, 'rename_no_replace') else M.os
                    name = 'rename_no_replace' if owner is M else 'link'
                    publish = getattr(owner, name)
                    stop_at = {'published-last': list(M.targets())[-1],
                               'published-header': M.LIB / 'header-verify.sh'}.get(boundary)
                    def crash_after_publication(*args, **kwargs):
                        publish(*args, **kwargs)
                        if stop_at is None or args[1] == stop_at:
                            os.kill(os.getpid(), signal.SIGKILL)
                    setattr(owner, name, crash_after_publication)
                M.install()
            except BaseException:
                os._exit(91)
            os._exit(92)
        _, status = os.waitpid(pid, 0)
        self.assertTrue(os.WIFSIGNALED(status), 'child did not reach the publication boundary')
        self.assertEqual(os.WTERMSIG(status), signal.SIGKILL)

    def assert_exact_partial_inventory(self):
        expected = set(M.targets())
        present = {p for d in (M.LIB, M.MOD) for p in d.iterdir()}
        self.assertLessEqual(present, expected)
        for path in present:
            self.assertEqual(path.stat().st_nlink, 1)

    def test_killed_before_publication_can_resume_without_extra_component_files(self):
        neighbor = self.root / '.v56-exitrd-unrelated'
        neighbor.write_bytes(b'preserve this unrelated file')
        self.kill_install_at('staged')
        self.assert_exact_partial_inventory()
        self.assertEqual(M.component_state(), 'not-installed')
        M.install()
        self.assertEqual(M.component_state(), 'installed-trial')
        self.assertEqual(neighbor.read_bytes(), b'preserve this unrelated file')

    def test_killed_after_publication_leaves_one_link_and_can_resume(self):
        self.kill_install_at('published')
        first = next(iter(M.targets()))
        self.assertEqual(first.read_bytes(), M.targets()[first])
        self.assertEqual(first.stat().st_nlink, 1)
        self.assert_exact_partial_inventory()
        self.assertEqual(M.component_state(), 'partially-installed')
        M.install()
        self.assertEqual(M.component_state(), 'installed-trial')

    def test_retry_after_final_rename_syncs_directories_without_rewriting_files(self):
        self.kill_install_at('published-last')
        self.assertEqual(M.component_state(), 'installed-trial')
        before = {p: (p.read_bytes(), p.stat()) for p in M.targets()}
        real_fsync = os.fsync
        for enabled in (False, True):
            with self.subTest(automatic_inclusion=enabled):
                if enabled:
                    M.AUTO.write_bytes(M.AUTO_CONFIG)
                synced = set()
                def record_sync(fd):
                    real_fsync(fd)
                    if stat.S_ISDIR(os.fstat(fd).st_mode):
                        synced.add(Path(os.readlink(f'/proc/self/fd/{fd}')))
                with mock.patch.object(M.os, 'fsync', side_effect=record_sync):
                    M.install()
                self.assertLessEqual({M.MOD, self.root}, synced)
                for path, (data, info) in before.items():
                    self.assertEqual(path.read_bytes(), data)
                    current = path.stat()
                    self.assertEqual((current.st_ino, current.st_mode, current.st_mtime_ns),
                                     (info.st_ino, info.st_mode, info.st_mtime_ns))

    def test_retry_syncs_retained_dependencies_before_publishing_module_entry(self):
        library_fs, module_fs = self.root / 'library-fs', self.root / 'module-fs'
        library_fs.mkdir()
        module_fs.mkdir()
        self.stack.enter_context(mock.patch.object(M, 'LIB', library_fs / 'exitrd'))
        self.stack.enter_context(mock.patch.object(M, 'MOD', module_fs / 'exitrd'))
        # Model separate mounts, each with its own adjacent staging directory.
        # File creation, rename, SIGKILL and fsync remain actual operations.
        real_read_text = Path.read_text
        def fdinfo(path, *args, **kwargs):
            text = real_read_text(path, *args, **kwargs)
            if path.parent == Path('/proc/self/fdinfo'):
                target = Path(os.readlink('/proc/self/fd/' + path.name))
                mount = '111111111' if target in (library_fs, M.LIB) else '222222222'
                text = '\n'.join('mnt_id:\t' + mount if line.startswith('mnt_id:') else line
                                 for line in text.splitlines())
            return text
        with mock.patch.object(Path, 'read_text', fdinfo):
            self.kill_install_at('published-header')
            header = M.LIB / 'header-verify.sh'
            before = (header.read_bytes(), header.stat().st_ino)
            self.assertEqual(M.component_state(), 'partially-installed')
            entry = M.MOD / 'module-setup.sh'
            self.assertFalse(entry.exists())
            synced = set()
            real_fsync, real_publish = os.fsync, M.rename_no_replace
            def record_sync(fd):
                real_fsync(fd)
                if stat.S_ISDIR(os.fstat(fd).st_mode):
                    synced.add(Path(os.readlink(f'/proc/self/fd/{fd}')))
            def publish(source, destination):
                if destination == entry:
                    self.assertLessEqual({M.LIB, library_fs, M.MOD, module_fs}, synced,
                                         'retained dependency directories must be durable before module publication')
                return real_publish(source, destination)
            with mock.patch.object(M.os, 'fsync', side_effect=record_sync), \
                    mock.patch.object(M, 'rename_no_replace', side_effect=publish):
                M.install()
        self.assertEqual(M.component_state(), 'installed-trial')
        self.assertEqual((header.read_bytes(), header.stat().st_ino), before)

    def test_existing_file_or_symlink_is_never_replaced(self):
        original = self.root / 'original'
        original.write_bytes(b'owner content')
        link = self.root / 'link'
        link.symlink_to(original)
        for path in (original, link):
            with self.subTest(path=path), self.assertRaises(FileExistsError):
                M.atomic_new(path, b'new content')
        self.assertEqual(original.read_bytes(), b'owner content')
        self.assertTrue(link.is_symlink())

    def test_publication_refuses_unsupported_no_replace_without_fallback(self):
        destination = self.root / 'new'
        with mock.patch.object(M, 'rename_no_replace', side_effect=OSError(errno.EOPNOTSUPP, 'unsupported')):
            with self.assertRaises(OSError):
                M.atomic_new(destination, b'inert')
        self.assertFalse(destination.exists())
        self.assertFalse(list(self.root.glob('.v56-exitrd-*')))

    def test_different_mount_id_is_rejected_before_any_component_publication(self):
        # Different bind mounts can share st_dev; simulate only fdinfo's mount
        # identity while preserving actual paths, file operations and st_dev.
        real_read_text = Path.read_text
        def fdinfo(path, *args, **kwargs):
            text = real_read_text(path, *args, **kwargs)
            if path.parent == Path('/proc/self/fdinfo'):
                target = Path(os.readlink('/proc/self/fd/' + path.name))
                if target == M.MOD:
                    text = '\n'.join('mnt_id:\t999999999' if line.startswith('mnt_id:') else line
                                     for line in text.splitlines())
            return text
        with mock.patch.object(Path, 'read_text', fdinfo):
            with self.assertRaisesRegex(M.IntegrationError, 'destination mount'):
                M.install()
        self.assertFalse(any(p.exists() for p in M.targets()))
        self.assertFalse(list(self.root.glob('.v56-exitrd-*')))

    def test_complete_library_on_another_mount_allows_missing_module_install(self):
        M.LIB.mkdir()
        for path, data in M.targets().items():
            if path.parent == M.LIB:
                path.write_bytes(data)
        original_inodes = {p: p.stat().st_ino for p in M.LIB.iterdir()}
        real_read_text = Path.read_text
        def fdinfo(path, *args, **kwargs):
            text = real_read_text(path, *args, **kwargs)
            if path.parent == Path('/proc/self/fdinfo'):
                target = Path(os.readlink('/proc/self/fd/' + path.name))
                if target == M.LIB:
                    text = '\n'.join('mnt_id:\t999999999' if line.startswith('mnt_id:') else line
                                     for line in text.splitlines())
            return text
        with mock.patch.object(Path, 'read_text', fdinfo):
            try:
                M.install()
            except M.IntegrationError as exc:
                self.fail(f'An already complete library must not block the missing module: {exc}')
        self.assertEqual(M.component_state(), 'installed-trial')
        self.assertEqual(original_inodes, {p: p.stat().st_ino for p in M.LIB.iterdir()})
        self.assertEqual((M.MOD / 'module-setup.sh').read_bytes(), b'# inert module-setup.sh')

    def test_missing_mount_identity_fails_closed(self):
        M.LIB.mkdir()
        real_read_text = Path.read_text
        def fdinfo(path, *args, **kwargs):
            if path.parent == Path('/proc/self/fdinfo'):
                return 'pos:\t0\nflags:\t0100000\n'
            return real_read_text(path, *args, **kwargs)
        with mock.patch.object(Path, 'read_text', fdinfo):
            with self.assertRaisesRegex(M.IntegrationError, 'staging mount'):
                M.atomic_new(M.LIB / 'payload-builder.py', b'inert')
        self.assertFalse(list(M.LIB.iterdir()))
        self.assertFalse(list(self.root.glob('.v56-exitrd-*')))


if __name__ == '__main__':
    unittest.main()
