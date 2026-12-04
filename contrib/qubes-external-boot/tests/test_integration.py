"""Trial controller tests with inert files and mocked host/maintenance commands."""
import contextlib
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

BASE = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location('integration_under_test', BASE / 'integrate.py')
M = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(M)
NAMES = ('payload-builder.py', 'candidate-verify.py', 'header-verify.sh', 'stage-exitrd.sh', 'module-setup.sh')


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='exitrd-integration-inert-')
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.ram = self.root / 'ram'
        self.ram.mkdir()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        for name, value in {'LIB': self.root / 'lib', 'MOD': self.root / 'module',
                            'AUTO': self.root / 'autoconf', 'RAM': self.ram,
                            'FILES': {n: '# inert ' + n + '\n' for n in NAMES}}.items():
            self.stack.enter_context(mock.patch.object(M, name, value))
        # The test directories belong to the unprivileged test user; production
        # root/path permission guards are not disabled in the delivery.
        self.stack.enter_context(mock.patch.object(M, 'trusted_parents'))
        self.stack.enter_context(mock.patch.object(M, 'trusted_bytes', side_effect=lambda p, **kw: p.read_bytes()))
        self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))

    def test_install_is_opt_in_and_does_not_create_autoconfig(self):
        M.install()
        for path, content in M.targets().items():
            self.assertEqual(path.read_bytes(), content)
        self.assertFalse(M.AUTO.exists())
        self.assertFalse(list(self.ram.iterdir()))
        self.assertEqual(list(M.targets())[-1], M.MOD / 'module-setup.sh')

    def test_exact_install_can_be_repeated_without_overwriting(self):
        M.install()
        inodes = {p: p.stat().st_ino for p in M.targets()}
        with mock.patch.object(M, 'atomic_new', side_effect=AssertionError('unexpected rewrite')):
            M.install()
        self.assertEqual(inodes, {p: p.stat().st_ino for p in M.targets()})

    def test_partial_install_can_resume_then_remove_exact_files(self):
        real = M.atomic_new
        calls = 0
        def interrupted(path, data, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 3:
                raise OSError('inert interruption')
            real(path, data, **kwargs)
        with mock.patch.object(M, 'atomic_new', side_effect=interrupted):
            with self.assertRaises(OSError):
                M.install()
        self.assertFalse((M.MOD / 'module-setup.sh').exists())
        M.install()
        M.uninstall_staged()
        self.assertFalse(M.LIB.exists())
        self.assertFalse(M.MOD.exists())

    def test_existing_unrelated_file_prevents_all_writes(self):
        M.MOD.mkdir()
        (M.MOD / 'foreign').write_text('keep')
        with self.assertRaises(M.IntegrationError):
            M.install()
        self.assertFalse(M.LIB.exists())
        self.assertEqual((M.MOD / 'foreign').read_text(), 'keep')

    def test_modified_component_is_never_overwritten_or_removed(self):
        M.install()
        path = M.LIB / 'payload-builder.py'
        path.write_text('different')
        for action in (M.install, M.uninstall_staged):
            with self.assertRaises(M.IntegrationError):
                action()
            self.assertTrue(all(p.exists() for p in M.targets()))
            self.assertEqual(path.read_text(), 'different')

    def test_enabled_auto_config_prevents_trial_mutations(self):
        M.AUTO.write_text('enabled')
        for action in (M.install, M.uninstall_staged):
            with self.assertRaises(M.IntegrationError):
                action()
        self.assertFalse(M.LIB.exists())

    def test_atomic_publication_does_not_overwrite_existing_path(self):
        dest = self.root / 'existing'
        dest.write_text('original')
        with self.assertRaises(FileExistsError):
            M.atomic_new(dest, b'new')
        self.assertEqual(dest.read_text(), 'original')
        self.assertFalse(list(self.root.glob('.v56-exitrd-*')))

    def test_prior_candidate_or_receipt_prevents_build(self):
        M.install()
        for name in ('prova-test.img', 'exitrd-checked-test.json', 'verified-test.sha256'):
            existing = self.ram / name
            existing.write_text('preserve')
            with mock.patch.object(M, 'maintenance_guard'), mock.patch.object(M, 'guarded') as build:
                with self.assertRaises(M.IntegrationError):
                    M.candidate('test')
                build.assert_not_called()
            self.assertEqual(existing.read_text(), 'preserve')
            existing.unlink()

    def test_invalid_kernel_is_rejected_before_commands(self):
        for kernel in ('../kernel', '/tmp/kernel', 'x;touch bad', '-x', 'x y', ''):
            with self.subTest(kernel=kernel), mock.patch.object(M, 'maintenance_guard') as guard:
                with self.assertRaises(M.IntegrationError):
                    M.candidate(kernel)
                guard.assert_not_called()

    def setup_verification(self):
        M.install()
        result = {'schema': 1, 'status': 'verified', 'kernel': 'test',
                  'image_sha256': 'a' * 64, 'payload_sha256': 'b' * 64,
                  'verification': 'static-only'}
        self.stack.enter_context(mock.patch.object(M, 'maintenance_guard'))
        return result

    def test_receipt_requires_both_header_and_exitrd_verification(self):
        result = self.setup_verification()
        with mock.patch.object(M, 'image_digest', return_value='a' * 64), mock.patch.object(M, 'query', side_effect=['', json.dumps(result)]) as query:
            M.verify('test')
        self.assertIn('verify_image "$1"', query.call_args_list[0].args[0][2])
        self.assertEqual(json.loads((self.ram / 'exitrd-checked-test.json').read_text()), result)
        self.assertFalse((self.ram / 'verified-test.sha256').exists())

    def test_header_failure_never_runs_verifier_or_creates_receipt(self):
        self.setup_verification()
        with mock.patch.object(M, 'image_digest', return_value='a' * 64), mock.patch.object(M, 'query', side_effect=M.IntegrationError('header mismatch')) as query:
            with self.assertRaises(M.IntegrationError):
                M.verify('test')
        self.assertEqual(query.call_count, 1)
        self.assertFalse((self.ram / 'exitrd-checked-test.json').exists())

    def test_drift_between_header_and_exitrd_checks_rejects_receipt(self):
        result = self.setup_verification()
        for hashes, returned in ((['a'*64, 'c'*64], result), (['c'*64], result)):
            with mock.patch.object(M, 'image_digest', side_effect=hashes), mock.patch.object(M, 'query', side_effect=['', json.dumps(returned)]):
                with self.assertRaises(M.IntegrationError):
                    M.verify('test')
            self.assertFalse((self.ram / 'exitrd-checked-test.json').exists())

    def test_malformed_success_reports_do_not_create_receipt(self):
        correct = self.setup_verification()
        for field, value in [('status','failed'), ('kernel','other'), ('verification','runtime'), ('payload_sha256',None)]:
            bad = dict(correct, **{field:value})
            with mock.patch.object(M, 'image_digest', return_value='a'*64), mock.patch.object(M, 'query', side_effect=['', json.dumps(bad)]):
                with self.assertRaises(M.IntegrationError):
                    M.verify('test')
            self.assertFalse((self.ram / 'exitrd-checked-test.json').exists())

    def test_builder_timeout_kills_descendants_and_keeps_log_in_ram(self):
        proc = mock.Mock(pid=1234)
        proc.wait.side_effect = [subprocess.TimeoutExpired('inert',600),0]
        with mock.patch.object(M.subprocess,'Popen',return_value=proc), mock.patch.object(M.os,'killpg') as kill:
            with self.assertRaises(subprocess.TimeoutExpired):
                M.guarded(['inert'],self.ram/'build.log')
            kill.assert_called_once_with(1234,M.signal.SIGKILL)
        self.assertTrue((self.ram/'build.log').exists())

    def test_cli_has_no_activation_or_automatic_enable(self):
        for action in ('activate','enable','reboot','poweroff','finish'):
            with mock.patch.object(M.sys,'argv',['exitrd-r4.py',action]), mock.patch.object(M,'host_check') as host, contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(M.main(),2)
                host.assert_not_called()


if __name__ == '__main__':
    unittest.main()
