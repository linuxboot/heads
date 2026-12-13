"""CLI startup preserves waitable child ownership despite inherited SIGCHLD ignore."""
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

BASE = Path(__file__).resolve().parents[1]

HARNESS = r'''
import importlib.util
from pathlib import Path
import os
import signal
import sys

entry, kind, directory = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
assert signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN, 'SIGCHLD was not inherited ignored'
spec = importlib.util.spec_from_file_location('inert_cli_under_test', entry)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
assert signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN, 'import changed process signal disposition'
core = module if kind == 'trial' else module.core

# A failing pre-fix run may auto-reap the child. Never signal a released PID
# from this fixture; the real query/waitid paths and their errors remain intact.
real_killpg = os.killpg
def signal_owned_group(pid, signum):
    if signum == 0:
        return real_killpg(pid, 0)
    try:
        os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | os.WNOHANG)
    except ChildProcessError:
        return
    # With SIG_IGN, a live child can exit and be auto-reaped after waitid.
    if signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN:
        return
    return real_killpg(pid, signum)
core.os.killpg = signal_owned_group

waits_completed = False
def child_waits():
    global waits_completed
    # Replace only host inspection with inert commands. Both actual controller
    # wait paths run under the disposition established by the real CLI main.
    result = core.query([sys.executable, '-c', 'print("query child completed")'], timeout=5)
    assert result == 'query child completed'
    log = directory / 'inert-build.log'
    core.guarded([sys.executable, '-c', 'print("build child completed")'], log)
    assert log.read_text().strip() == 'build child completed'
    waits_completed = True

if kind == 'trial':
    if not module.FILES:
        module.FILES = {name: '# inert' for name in
                        ('payload-builder.py', 'candidate-verify.py', 'header-verify.sh',
                         'stage-exitrd.sh', 'module-setup.sh')}
    def host_check():
        child_waits()
        return 'reviewed-r6'
    module.host_check = host_check
    module.component_state = lambda: 'installed-enabled'
else:
    def check():
        child_waits()
        return {'state': 'current'}
    module.check = check

sys.argv = [str(entry), 'check']
status = module.main()
assert status == 0, 'CLI check failed: ' + str(status)
assert signal.getsignal(signal.SIGCHLD) == signal.SIG_DFL
assert waits_completed, 'CLI did not exercise both child waits'
print('ENTRYPOINT_CHILD_WAITS_PASSED')
'''


class SigchldTests(unittest.TestCase):
    def assert_entrypoint_waits(self, filename, kind):
        with tempfile.TemporaryDirectory(prefix='exitrd-sigchld-inert-') as directory:
            harness = Path(directory) / 'harness.py'
            harness.write_text(HARNESS)
            # Exec, rather than a preexec_fn, proves SIG_IGN reaches the CLI
            # interpreter through the ordinary inherited process disposition.
            launcher = ('import os,signal,sys; '
                        'signal.signal(signal.SIGCHLD,signal.SIG_IGN); '
                        'os.execv(sys.executable,[sys.executable,"-I","-B",*sys.argv[1:]])')
            result = subprocess.run([sys.executable, '-I', '-B', '-c', launcher,
                                     str(harness), str(BASE / filename), kind, directory],
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('ENTRYPOINT_CHILD_WAITS_PASSED', result.stdout)

    def test_trial_source_normalizes_inherited_sigchld_only_at_cli_start(self):
        self.assert_entrypoint_waits('integrate.py', 'trial')

    def test_updater_source_normalizes_inherited_sigchld_only_at_cli_start(self):
        self.assert_entrypoint_waits('local-update.py', 'updater')

    def test_trial_delivery_normalizes_inherited_sigchld_only_at_cli_start(self):
        self.assert_entrypoint_waits('exitrd-r6.py', 'trial')

    def test_updater_delivery_normalizes_inherited_sigchld_only_at_cli_start(self):
        self.assert_entrypoint_waits('v56-maint-r6.py', 'updater')


if __name__ == '__main__':
    unittest.main()
