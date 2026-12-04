"""Simulate dracut's ignored module return status, with an inert guard stub."""
from pathlib import Path
import subprocess
import tempfile
import unittest


class ModuleFailureTest(unittest.TestCase):
    def test_failed_guard_exits_generator_instead_of_returning(self):
        original = (Path(__file__).resolve().parents[1] / 'module-setup.sh').read_text()
        with tempfile.TemporaryDirectory() as tmp:
            common = Path(tmp) / 'common.sh'
            common.write_text('ds_build_guard() { return 1; }\n')
            module = Path(tmp) / 'module.sh'
            module.write_text(original.replace('/usr/local/lib/datashur-maint/common.sh', str(common)))
            result = subprocess.run(['bash', '-c',
                                     'dfatal() { printf "FATAL\\n"; }; . "$1"; install; printf "SHOULD_NOT_CONTINUE\\n"',
                                     'inert-module-test', str(module)], stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, timeout=10)
            self.assertEqual(result.returncode, 1)
            self.assertIn('FATAL', result.stdout)
            self.assertNotIn('SHOULD_NOT_CONTINUE', result.stdout)


if __name__ == '__main__':
    unittest.main()
