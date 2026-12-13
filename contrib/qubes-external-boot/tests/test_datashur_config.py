"""Run the real dracut configuration against scalar and array inputs."""
from pathlib import Path
import subprocess
import unittest

CONFIG = Path(__file__).resolve().parents[1] / 'datashur/99-datashur-maint.conf'


class DatashurConfigTests(unittest.TestCase):
    def filter(self, declaration):
        script = declaration + '\nsource "$1"\nprintf "%s\\n" "${install_items[*]}"\n'
        result = subprocess.run(['bash', '-peuc', script, 'test-config', str(CONFIG)],
                                check=True, capture_output=True, text=True, timeout=5)
        return result.stdout.split()

    def test_array_header_config_is_removed_without_losing_other_items(self):
        for declaration in [
            'install_items=(/bin/true /etc/crypttab /bin/false)',
            'install_items=([3]=/bin/true [8]=/etc/crypttab [11]=/bin/false)',
            'install_items=(/etc/crypttab /bin/true /etc/crypttab /bin/false)',
        ]:
            with self.subTest(declaration=declaration):
                self.assertEqual(self.filter(declaration), ['/bin/true', '/bin/false'])

    def test_scalar_and_empty_config_preserved(self):
        self.assertEqual(self.filter('install_items=" /bin/true /etc/crypttab /bin/false "'),
                         ['/bin/true', '/bin/false'])
        self.assertEqual(self.filter('install_items=""'), [])
        self.assertEqual(self.filter('unset install_items'), [])

    def test_empty_filter_skips_dracut_install_multiple(self):
        for declaration in ('unset install_items', 'install_items=""',
                            'install_items=(/etc/crypttab /etc/crypttab)'):
            with self.subTest(declaration=declaration):
                # dracut 103 dispatches on the array length before word-splitting.
                script = declaration + '''
source "$1"
if ((${#install_items[@]})); then exit 1; fi
'''
                result = subprocess.run(['bash', '-pec', script, 'test', str(CONFIG)],
                                        capture_output=True, timeout=5)
                self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == '__main__':
    unittest.main()
