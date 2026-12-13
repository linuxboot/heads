#!/usr/bin/env python3
"""Embed the reviewed local components and prerequisite profiles in one file."""
import ast
import hashlib
import json
from pathlib import Path
import tempfile

HERE = Path(__file__).resolve().parent
NAMES = ('payload-builder.py', 'candidate-verify.py', 'header-verify.sh',
         'stage-exitrd.sh', 'module-setup.sh')

def main():
    source = (HERE / 'integrate.py').read_bytes().decode('utf-8')
    original = {name: (HERE / 'exitrd' / name).read_bytes() for name in NAMES}
    files = {name: data.decode('utf-8') for name, data in original.items()}
    profiles = json.loads((HERE / 'baseline-profiles.json').read_text(encoding='utf-8'))
    for marker, replacement in [
        ('FILES = {}  # populated by make-delivery.py', 'FILES = ' + repr(files)),
        ('BASELINE_PROFILES = []  # populated by make-delivery.py; never mixed across profiles',
         'BASELINE_PROFILES = ' + repr(profiles)),
    ]:
        if source.count(marker) != 1:
            raise ValueError('Unexpected delivery marker')
        source = source.replace(marker, replacement)
    parsed = ast.parse(source)
    compile(parsed, "exitrd-r6.py", "exec", dont_inherit=True)
    embedded = {node.targets[0].id: ast.literal_eval(node.value)
                for node in parsed.body if isinstance(node, ast.Assign)
                and isinstance(node.targets[0], ast.Name)
                and node.targets[0].id in {'FILES', 'BASELINE_PROFILES'}}
    if embedded != {'FILES': files, 'BASELINE_PROFILES': profiles}:
        raise ValueError('Embedded sources differ')
    if {name: text.encode('utf-8') for name, text in embedded['FILES'].items()} != original:
        raise ValueError('Embedded source bytes differ')
    destination = HERE / 'exitrd-r6.py'
    data = source.encode('utf-8')
    with tempfile.TemporaryDirectory(prefix='.exitrd-delivery-', dir=HERE) as directory:
        temporary = Path(directory) / destination.name
        temporary.write_bytes(data)
        temporary.replace(destination)
    print('Generated exitrd-r6.py; SHA256 ' + hashlib.sha256(data).hexdigest())

if __name__ == '__main__':
    main()
