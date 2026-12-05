"""Run the real dracut configuration against scalar and array inputs."""
from pathlib import Path
import subprocess
import unittest

CONFIG = Path(__file__).resolve().parents[1] / 'datashur/99-datashur-maint.conf'


class DatashurConfigTests(unittest.TestCase):
    def filter(self, declaration):
        script = declaration + '\nsource "$1"\nprintf "%s\\n" "${install_items[*]}"\n'
        result = subprocess.run(['bash', '-euc', script, 'test-config', str(CONFIG)],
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


if __name__ == '__main__':
    unittest.main()
