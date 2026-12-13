#!/usr/bin/python3
"""Embed the reviewed sources in the standalone, code-only local updater."""
import hashlib
import json
from pathlib import Path
import tempfile

HERE = Path(__file__).resolve().parent
EXITRD_NAMES = ('payload-builder.py', 'candidate-verify.py', 'header-verify.sh',
                'stage-exitrd.sh', 'module-setup.sh')
DS_NAMES = ('common.sh', 'datashur-maint', 'module-setup.sh', '99-datashur-maint.conf')


def substitute(source, marker, value):
    if source.count(marker) != 1:
        raise ValueError('Unexpected source marker: ' + marker)
    return source.replace(marker, value)


def build():
    core_source = (HERE / 'integrate.py').read_bytes().decode('utf-8')
    files = {n: (HERE / 'exitrd' / n).read_bytes().decode('utf-8') for n in EXITRD_NAMES}
    profiles = json.loads((HERE / 'baseline-profiles.json').read_text(encoding='utf-8'))
    core_source = substitute(core_source, 'FILES = {}  # populated by make-delivery.py', 'FILES = ' + repr(files))
    core_source = substitute(core_source,
        'BASELINE_PROFILES = []  # populated by make-delivery.py; never mixed across profiles',
        'BASELINE_PROFILES = ' + repr(profiles))
    compile(core_source, "<reviewed-v56-core>", "exec", dont_inherit=True)
    local = (HERE / 'local-update.py').read_bytes().decode('utf-8')
    local = substitute(local, "PREVIOUS_COMMON = ''  # populated by make-local-delivery.py",
                       'PREVIOUS_COMMON = ' + repr((HERE / 'historical-r6-common.sh').read_bytes().decode('utf-8')))
    datashur = {n: (HERE / 'datashur' / n).read_bytes().decode('utf-8') for n in DS_NAMES}
    local = substitute(local, 'DATASHUR_FILES = {}  # populated by make-local-delivery.py',
                       'DATASHUR_FILES = ' + repr(datashur))
    # This executes only source embedded in this delivery, never installed
    # common.sh, imported modules from /usr/local, or backup file contents.
    prefix = ('#!/usr/bin/python3\n"""V56 R6: code-only update with a durable original-code backup."""\n'
              'import types\nCORE_SOURCE = ' + repr(core_source) + '\n'
              'core = types.ModuleType("v56_embedded_core")\n'
              'exec(compile(CORE_SOURCE, "<reviewed-v56-core>", "exec"), core.__dict__)\n')
    source = prefix + local
    compile(source, "v56-maint-r6.py", "exec", dont_inherit=True)
    return source


def main():
    destination = HERE / 'v56-maint-r6.py'
    data = build().encode('utf-8')
    with tempfile.TemporaryDirectory(prefix='.updater-delivery-', dir=HERE) as directory:
        temporary = Path(directory) / destination.name
        temporary.write_bytes(data)
        temporary.replace(destination)
    print('Generated v56-maint-r6.py; SHA256 ' + hashlib.sha256(data).hexdigest())


if __name__ == '__main__':
    main()
