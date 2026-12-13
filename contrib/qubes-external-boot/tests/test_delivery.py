"""Deliveries preserve reviewed bytes and survive failed publication."""
import ast
import contextlib
import hashlib
import importlib.util
import io
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

BASE = Path(__file__).resolve().parents[1]


def prepare_generator(root, generator):
    for name in ('integrate.py', 'local-update.py', 'baseline-profiles.json',
                 'historical-r6-common.sh'):
        shutil.copyfile(BASE / name, root / name)
    for name in ('exitrd', 'datashur'):
        shutil.copytree(BASE / name, root / name,
                        ignore=shutil.ignore_patterns('tests', '__pycache__'))
    spec = importlib.util.spec_from_file_location('generator_under_test', BASE / generator)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.HERE = root
    return module


class DeliveryTests(unittest.TestCase):
    def test_reported_hash_belongs_to_this_publication(self):
        for generator in ('make-delivery.py', 'make-local-delivery.py'):
            with self.subTest(generator=generator), tempfile.TemporaryDirectory() as directory:
                module = prepare_generator(Path(directory), generator)
                published = []
                original_replace = Path.replace

                def replace_then_publish_another(temporary, destination):
                    published.append(hashlib.sha256(temporary.read_bytes()).hexdigest())
                    original_replace(temporary, destination)
                    other = Path(directory) / 'other'
                    other.write_bytes(b'a different build')
                    original_replace(other, destination)

                with mock.patch.object(Path, 'replace', replace_then_publish_another), \
                        contextlib.redirect_stdout(io.StringIO()) as output:
                    module.main()
                self.assertEqual(published, [output.getvalue().strip().split()[-1]])

    def test_delivery_embeds_original_utf8_bytes_without_newline_conversion(self):
        def literals(source, names):
            return {node.targets[0].id: ast.literal_eval(node.value)
                    for node in ast.parse(source).body
                    if isinstance(node, ast.Assign)
                    and isinstance(node.targets[0], ast.Name)
                    and node.targets[0].id in names}
        for generator, output in [('make-delivery.py', 'exitrd-r6.py'),
                                  ('make-local-delivery.py', 'v56-maint-r6.py')]:
            with self.subTest(generator=generator), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                module = prepare_generator(root, generator)
                for name in ('exitrd/header-verify.sh', 'datashur/common.sh',
                             'historical-r6-common.sh'):
                    source = root / name
                    source.write_bytes((source.read_bytes() + '# caffè\n'.encode()).replace(b'\n', b'\r\n'))
                with contextlib.redirect_stdout(io.StringIO()):
                    module.main()
                delivery = (root / output).read_bytes().decode('utf-8')
                if generator == 'make-local-delivery.py':
                    embedded = literals(delivery, {'CORE_SOURCE', 'DATASHUR_FILES', 'PREVIOUS_COMMON'})
                    self.assertEqual(embedded['PREVIOUS_COMMON'].encode('utf-8'),
                                     (root / 'historical-r6-common.sh').read_bytes())
                    self.assertEqual(set(embedded['DATASHUR_FILES']),
                                     {'99-datashur-maint.conf', 'common.sh', 'datashur-maint', 'module-setup.sh'})
                    for name, source in embedded['DATASHUR_FILES'].items():
                        self.assertEqual(source.encode('utf-8'), (root / 'datashur' / name).read_bytes())
                    delivery = embedded['CORE_SOURCE']
                embedded = literals(delivery, {'FILES'})['FILES']
                self.assertEqual(set(embedded), {'payload-builder.py', 'candidate-verify.py', 'header-verify.sh',
                                                 'stage-exitrd.sh', 'module-setup.sh'})
                for name, source in embedded.items():
                    self.assertEqual(source.encode('utf-8'), (root / 'exitrd' / name).read_bytes())

    def test_uncompilable_controller_preserves_previous_delivery(self):
        for generator, output in [('make-delivery.py', 'exitrd-r6.py'),
                                  ('make-local-delivery.py', 'v56-maint-r6.py')]:
            with self.subTest(generator=generator), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                module = prepare_generator(root, generator)
                # The parser accepts a return statement at module scope. Compilation rejects it.
                with (root / 'integrate.py').open('a', encoding='utf-8') as controller:
                    controller.write('\nreturn\n')
                destination = root / output
                destination.write_bytes(b'previous complete delivery')
                output_stream = io.StringIO()
                with contextlib.redirect_stdout(output_stream), self.assertRaises(SyntaxError):
                    module.main()
                self.assertEqual(destination.read_bytes(), b'previous complete delivery')
                self.assertEqual(output_stream.getvalue(), '')

    def test_partial_write_preserves_previous_delivery_and_removes_staging(self):
        for generator, output in [('make-delivery.py', 'exitrd-r6.py'),
                                  ('make-local-delivery.py', 'v56-maint-r6.py')]:
            with self.subTest(generator=generator), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                module = prepare_generator(root, generator)
                destination = root / output
                destination.write_bytes(b'previous complete delivery')
                before = set(root.iterdir())
                real_write = Path.write_bytes
                def full_disk(path, data):
                    real_write(path, data[:40])
                    raise OSError('inert filesystem full')
                with mock.patch.object(Path, 'write_bytes', full_disk), \
                        contextlib.redirect_stdout(io.StringIO()), \
                        self.assertRaisesRegex(OSError, 'filesystem full'):
                    module.main()
                self.assertEqual(destination.read_bytes(), b'previous complete delivery')
                self.assertEqual(set(root.iterdir()), before)


if __name__ == '__main__':
    unittest.main()
