"""Simulate dracut's ignored module return status, with an inert guard stub."""
import fcntl
import hashlib
import os
import sys
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest


def run_generator(command, *, env=None, **kwargs):
    # A returned failure must reach the next command in the generator. Bash
    # startup files and exported shell options could otherwise enable errexit.
    env = dict(os.environ if env is None else env)
    env.pop('BASH_ENV', None)
    env.pop('SHELLOPTS', None)
    return subprocess.run(command, env=env, **kwargs)


class ModuleFailureTest(unittest.TestCase):
    def test_driverless_outer_build_is_rejected_with_historical_maintenance(self):
        package = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock = root / 'maintenance.lock'
            lock.touch(mode=0o600)
            lock.write_bytes(b'datashur-maint: created private v1\n')
            common = root / 'common.sh'
            # Stop when the actual old build guard reaches the V56 host check.
            common.write_bytes((package / 'historical-r6-common.sh').read_bytes() +
                               b'\nds_host() { exit 23; }\n')
            module = root / 'module.sh'
            module.write_text((package / 'exitrd/module-setup.sh').read_text()
                              .replace('/usr/local/lib/datashur-maint/common.sh', shlex.quote(str(common)))
                              .replace('/run/datashur-maint.lock', shlex.quote(str(lock))))
            script = 'unset DS_LOCK_FD; uefi=no; no_kernel=$2; dfatal() { echo "$*" >&2; }; . "$1"; install; exit 99'
            for mode, expected in [('yes', 1), ('no', 23)]:
                with self.subTest(no_kernel=mode):
                    result = run_generator(['bash', '-c', script, 'test', str(module), mode],
                                           text=True, capture_output=True, timeout=5)
                    self.assertEqual(result.returncode, expected, result.stderr)
                    if mode == 'yes':
                        self.assertIn('--no-kernel', result.stderr)

    def test_legacy_cli_inherits_unnamed_lock_without_bypassing_other_holder(self):
        source = (Path(__file__).resolve().parents[1] / 'module-setup.sh').read_text()
        with tempfile.TemporaryDirectory(prefix='legacy module lock ') as directory:
            root = Path(directory)
            lock = root / 'maintenance.lock'
            common = root / 'common.sh'
            # Stop at the first guard and verify that an independent opener
            # cannot acquire the lock while the module is using it.
            common.write_text('ds_build_guard() {\n'
                              '  [[ /proc/self/fd/$DS_LOCK_FD -ef $lock_path ]] || exit 90\n'
                              '  if flock -n "$lock_path" -c true; then exit 91; fi\n'
                              '  flock -n "$DS_LOCK_FD" || exit 92\n'
                              '  exit 23\n}\n')
            module = root / 'module.sh'
            module.write_text(source.replace('/usr/local/lib/datashur-maint/common.sh', shlex.quote(str(common)))
                              .replace('/run/datashur-maint.lock', shlex.quote(str(lock))))
            script = 'unset DS_LOCK_FD; lock_path=$2; uefi=$3; dfatal() { :; }; . "$1"; install; echo DRACUT_CONTINUED'
            def invoke(fds, uefi='no'):
                result = run_generator(['bash', '-c', script, 'test', str(module), str(lock), uefi],
                                       pass_fds=fds, capture_output=True, timeout=5)
                self.assertNotIn(b'DRACUT_CONTINUED', result.stdout)
                return result.returncode

            # An updated creator marks a private inode before a legacy CLI opens
            # it. Retain the original case with multiple inherited descriptions.
            lock.touch(mode=0o600)
            lock.write_bytes(b'datashur-maint: created private v1\n')
            with lock.open('a') as other, lock.open('a') as owner:
                fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(invoke((other.fileno(),)), 1)  # unrelated holder
                self.assertEqual(invoke((other.fileno(), owner.fileno())), 23)
                self.assertEqual(invoke((owner.fileno(),), uefi='yes'), 1)
            lock.write_bytes(b'')  # an older private creator leaves no marker
            with lock.open('rb'):
                self.assertEqual(invoke(()), 1)
            with lock.open('a') as owner:
                fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(invoke((owner.fileno(),)), 23)
            self.assertEqual(invoke(()), 23)  # direct dracut acquires its own lock
            lock.chmod(0o644)
            self.assertEqual(invoke(()), 1)
            self.assertEqual(lock.stat().st_mode & 0o777, 0o644)

    def test_kernel_only_dispatch_rejects_an_image_without_shutdown_tools(self):
        module = Path(__file__).resolve().parents[1] / 'module-setup.sh'
        # With --kernel-only dracut 103 skips install entirely. Its default
        # installkernel is a successful no-op unless a module overrides it.
        script = 'installkernel() { true; }; dfatal() { echo "$*"; }; . "$1"; kernel_only=$2; installkernel'
        for mode, expected in (('yes', 1), ('no', 0)):
            with self.subTest(mode=mode):
                result = run_generator(['bash', '-c', script, 'test', str(module), mode],
                                        text=True, capture_output=True, timeout=5)
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
                if mode == 'yes':
                    self.assertIn('full initramfs', result.stdout)

    def test_exitrd_module_rejects_late_overlays_before_building(self):
        source = (Path(__file__).resolve().parents[1] / 'module-setup.sh').read_text()
        with tempfile.TemporaryDirectory(prefix='exitrd include ') as directory:
            root = Path(directory)
            work = root / 'ram/tmp/dracut'
            image = work / 'initramfs'
            (image / 'usr/lib/dracut').mkdir(parents=True)
            (image / 'var/lib/dracut/hooks/pre-pivot').mkdir(parents=True)
            (image / 'lib').symlink_to('usr/lib')
            (image / 'usr/lib/dracut/hooks').symlink_to('../../../var/lib/dracut/hooks')
            common = root / 'common.sh'
            # Older libraries have no guard for the optional exitrd.
            common.write_text('ds_build_lock() { :; }\nds_build_guard() { :; }\n')
            module = root / 'module.sh'
            module.write_text(source.replace('/usr/local/lib/datashur-maint/common.sh', shlex.quote(str(common)))
                              .replace('/usr/bin/python3 -I /usr/local/lib/v56-exitrd/payload-builder.py', 'builder'))
            script = '''
DS_RAM=$2/ram DRACUT_TMPDIR=$2/ram/tmp/dracut initdir=$2/ram/tmp/dracut/initramfs
kernel=test
include_target=(/opt/first "$3")
dfatal() { echo "$*" >&2; }
builder() { exit 23; } # Stop at the boundary before generating any image.
. "$1"
install
echo module-returned
'''
            hook = 'hooks/pre-pivot/98-stage-exitrd.sh'
            refused = ('/usr/lib/v56-exitrd', '/lib/v56-exitrd/payload.cpio',
                       '/usr/lib/v56-exitrd/payload.sha256', '/usr/lib/v56-exitrd/metadata.json',
                       '/usr/lib/dracut', '/lib/dracut/' + hook, '/var/lib/dracut/' + hook,
                       '/var/lib/dracut/hooks/pre-pivot')
            allowed = ('/opt/with spaces', '/usr/lib/v56-exitrd/notes',
                       '/var/lib/dracut/hooks/pre-pivot/another-hook.sh')
            for target in (*refused, *allowed):
                with self.subTest(target=target):
                    result = run_generator(['bash', '-u', '-c', script, 'test', str(module), str(root), target],
                                            capture_output=True, text=True, timeout=5)
                    if target in refused:
                        self.assertEqual(result.returncode, 1, result.stderr)
                        self.assertIn('--include', result.stderr)
                        self.assertNotIn('module-returned', result.stdout)
                    else:
                        self.assertEqual(result.returncode, 23, result.stderr)

    def test_legacy_overlay_guard_preserves_independent_trees(self):
        module = Path(__file__).resolve().parents[1] / 'module-setup.sh'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'image/optional').mkdir(parents=True)
            aliases = root / 'aliases'
            aliases.mkdir()
            (aliases / 'alias').symlink_to('../usr/lib/v56-exitrd')
            files = root / 'files'
            files.mkdir()
            (files / 'metadata.json').write_text('fixture')
            script = '''
initdir=$2/image
include_src=("$2/aliases" "$2/files")
include_target=(/optional "$3")
dfatal() { echo "$*" >&2; }
. "$1"
v56_exitrd_check_includes
'''
            for target, expected in [('/optional/alias', 1), ('/elsewhere', 0)]:
                with self.subTest(target=target):
                    result = run_generator(['bash', '-u', '-c', script, 'test', str(module), tmp, target],
                                           capture_output=True, text=True, timeout=5)
                    self.assertEqual(result.returncode, expected, result.stderr)
                    if expected:
                        self.assertIn('--include', result.stderr)

    def test_each_attempt_releases_only_its_bulk_and_retains_diagnostics(self):
        original = (Path(__file__).resolve().parents[1] / 'module-setup.sh').read_text()
        cases = [('builder', ''), ('metadata', ''), ('hook', ''), ('interrupt', ''), ('none', ''),
                 ('none', 'mktemp'), ('none', 'mv'), ('hook', 'mv'), ('bulk', '')]
        for failure, diagnostic_error in cases:
            with self.subTest(failure=failure, diagnostic_error=diagnostic_error), tempfile.TemporaryDirectory(prefix="module bulk's test ") as tmp:
                root = Path(tmp)
                ram = root / 'ram'
                (ram / 'tmp' / 'v56-exitrd.previous').mkdir(parents=True)
                previous = ram / 'tmp' / 'v56-exitrd.previous' / 'raw.cpio'
                previous.write_bytes(b'previous attempt remains available')
                common = root / 'common.sh'
                common.write_text('ds_build_lock() { return 0; }\nds_build_guard() { return 0; }\n')
                module = root / 'module.sh'
                module.write_text(original.replace('/usr/local/lib/datashur-maint/common.sh', shlex.quote(str(common)))
                                  .replace('/usr/bin/python3 -I /usr/local/lib/v56-exitrd/payload-builder.py', 'inert_builder'))
                script = '''
DS_RAM=$2
retained_image=$3
failure=$4
diagnostic_error=$5
# dracut 103 allocates this tree, installs both traps, and only then
# sources the module and calls install in the dracut shell.
readonly DRACUT_TMPDIR="$(mktemp -d "$DS_RAM/tmp/dracut.XXXXXX")"
readonly initdir="$DRACUT_TMPDIR/initramfs"
mkdir "$initdir"
keep=
trap 'ret=$?; [[ $keep ]] || rm -rf -- "$DRACUT_TMPDIR"; exit "$ret"' EXIT
trap 'exit 1' INT
kernel=inert
moddir=/inert
dfatal() { printf 'FATAL\\n'; }
dwarn() { echo "WARNING: $*" >&2; }
mktemp() {
    if [[ $diagnostic_error == mktemp && $2 == "$DS_RAM/tmp/v56-exitrd.XXXXXX" ]]; then return 1; fi
    command mktemp "$@"
}
mv() {
    if [[ $diagnostic_error == mv && $1 == -T ]]; then return 1; fi
    command mv "$@"
}
inert_builder() {
    local work arg
    for arg; do [[ $arg != --supervised ]] || return 42; done
    while [ "$#" -gt 0 ]; do
        if [ "$1" = --work ]; then work=$2; shift; fi
        shift
    done
    mkdir -p "$work/builder/tmp/scratch" "$work/builder/conf"
    printf raw > "$work/builder/raw.cpio"
    printf scratch > "$work/builder/tmp/scratch/large"
    printf payload > "$work/payload.cpio"
    printf metadata > "$work/metadata.json"
    printf diagnostic > "$work/diagnostic.log"
    printf 'dracut diagnostic' > "$work/builder/dracut.log"
    if [[ $failure == bulk ]]; then
        rm -- "$work/builder/raw.cpio" && mkdir "$work/builder/raw.cpio" || return 1
    fi
    if [[ $failure == interrupt ]]; then
        printf '%s' "$work" > "$retained_image.work"
        bash -c 'kill -INT "$PPID"'
    fi
    [ "$failure" != builder ]
}
inst_dir() { mkdir -p "$initdir$1"; }
inst_simple() {
    [ "$failure" != metadata ] || [ "${1##*/}" != metadata.json ] || return 1
    cp -- "$1" "$initdir$2"
}
inst_multiple() { return 0; }
inst_hook() { [ "$failure" != hook ]; }
. "$1"
install
cp -r -- "$initdir" "$retained_image"
printf 'COMPLETED\\n'
'''
                # A background CI may inherit SIGINT ignored. Dracut must
                # enter the harness able to install its actual INT trap.
                launcher = ('import os,signal,sys; signal.signal(signal.SIGINT,signal.SIG_DFL); '
                            'os.execv("/bin/bash", ["bash", *sys.argv[1:]])')
                result = run_generator([sys.executable, '-I', '-c', launcher, '-c', script,
                                         'inert-module-test', str(module), str(ram), str(root / 'initdir'),
                                         failure, diagnostic_error], capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 0 if failure == 'none' else 1, result.stderr)
                works = [p for p in (ram / 'tmp').iterdir() if p.name != 'v56-exitrd.previous']
                self.assertEqual(previous.read_bytes(), b'previous attempt remains available')
                self.assertEqual('COMPLETED' in result.stdout, failure == 'none')
                self.assertEqual('WARNING: V56 exitrd: could not retain diagnostic files' in result.stderr,
                                 bool(diagnostic_error), result.stderr)
                if failure == 'interrupt':
                    self.assertTrue((root / 'initdir.work').is_file(), 'signal must follow both archives')
                    self.assertEqual(works, [], 'outer dracut cleanup left interrupted build scratch')
                    continue
                if failure == 'none':
                    installed = root / 'initdir/usr/lib/v56-exitrd'
                    self.assertEqual((installed / 'payload.cpio').read_bytes(), b'payload')
                    self.assertEqual((installed / 'metadata.json').read_bytes(), b'metadata')
                    self.assertEqual((installed / 'payload.sha256').read_text(),
                                     hashlib.sha256(b'payload').hexdigest() + '  payload.cpio\n')
                if diagnostic_error or failure == 'bulk':
                    self.assertEqual(works, [], 'outer dracut cleanup left build scratch')
                    continue
                self.assertEqual(len(works), 1)
                work = works[0]
                for bulk in ('builder/raw.cpio', 'builder/tmp', 'payload.cpio'):
                    self.assertFalse((work / bulk).exists(), bulk)
                self.assertEqual((work / 'diagnostic.log').read_text(), 'diagnostic')
                self.assertEqual((work / 'builder/dracut.log').read_text(), 'dracut diagnostic')
                self.assertEqual((work / 'metadata.json').read_text(), 'metadata')

    def test_trial_owner_must_contain_the_current_dracut_workspace(self):
        original = (Path(__file__).resolve().parents[1] / 'module-setup.sh').read_text()
        for owner_kind in ('current', 'outside-ram', 'previous', 'missing'):
            with self.subTest(owner=owner_kind), tempfile.TemporaryDirectory(prefix="module owner's test ") as tmp:
                root = Path(tmp)
                ram = root / 'ram'
                scratch = ram / 'tmp/exitrd-scratch-current'
                dracut_tmp = scratch / 'dracut.inert'
                dracut_tmp.mkdir(parents=True)
                previous = ram / 'tmp/exitrd-scratch-previous'
                previous.mkdir()
                (previous / 'keep').write_bytes(b'prior work')
                outside = root / 'outside'
                outside.mkdir()
                owner = {'current': scratch, 'outside-ram': outside, 'previous': previous,
                         'missing': ram / 'tmp/missing'}[owner_kind]
                common = root / 'common.sh'
                common.write_text('ds_build_lock() { return 0; }\nds_build_guard() { return 0; }\n')
                module = root / 'module.sh'
                module.write_text(original.replace('/usr/local/lib/datashur-maint/common.sh', shlex.quote(str(common)))
                                  .replace('/usr/bin/python3 -I /usr/local/lib/v56-exitrd/payload-builder.py', 'inert_builder'))
                marker = root / 'builder-args'
                script = '''set -uo pipefail
DS_RAM=$2
V56_EXITRD_SCRATCH=$3
DRACUT_TMPDIR=$4
marker=$5
kernel=inert
dfatal() { printf 'FATAL\\n'; }
inert_builder() {
    printf '%s\\n' "$@" > "$marker"
    return 1
}
. "$1"
install
printf 'SHOULD_NOT_CONTINUE\\n'
'''
                result = run_generator(['bash', '-c', script, 'inert-module-test', str(module), str(ram),
                                         str(owner), str(dracut_tmp), str(marker)],
                                        capture_output=True, text=True, timeout=10)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn('FATAL', result.stdout)
                self.assertNotIn('SHOULD_NOT_CONTINUE', result.stdout)
                self.assertEqual(marker.exists(), owner_kind == 'current')
                if marker.exists():
                    args = marker.read_text().splitlines()
                    self.assertIn('--supervised', args)
                    self.assertIn('--work', args)
                    self.assertEqual(Path(args[args.index('--work') + 1]).parent, scratch)
                self.assertEqual((previous / 'keep').read_bytes(), b'prior work')
                self.assertEqual(set((ram / 'tmp').iterdir()), {scratch, previous})
                self.assertFalse(list(outside.iterdir()))

    def test_failed_guard_exits_generator_instead_of_returning(self):
        original = (Path(__file__).resolve().parents[1] / 'module-setup.sh').read_text()
        with tempfile.TemporaryDirectory(prefix="module guard's test ") as tmp:
            common = Path(tmp) / 'common.sh'
            common.write_text('ds_build_lock() { return 0; }\nds_build_guard() { printf "GUARD_EXECUTED\\n"; return 1; }\n')
            module = Path(tmp) / 'module.sh'
            module.write_text(original.replace('/usr/local/lib/datashur-maint/common.sh', shlex.quote(str(common))))
            startup = Path(tmp) / 'startup'
            startup.write_text('set -e\n')
            def invoke():
                return run_generator(['bash', '-c',
                                       'dfatal() { printf "FATAL\\n"; }; . "$1"; install; printf "SHOULD_NOT_CONTINUE\\n"',
                                       'inert-module-test', str(module)], capture_output=True, text=True, timeout=10,
                                      env=os.environ | {'BASH_ENV': str(startup), 'SHELLOPTS': 'errexit'})
            result = invoke()
            self.assertEqual(result.returncode, 1)
            self.assertIn('GUARD_EXECUTED', result.stdout)
            self.assertIn('FATAL', result.stdout)
            self.assertNotIn('SHOULD_NOT_CONTINUE', result.stdout)
            module.write_text('install() { return 1; }\n')
            returned = invoke()
            self.assertEqual(returned.returncode, 0)
            self.assertIn('SHOULD_NOT_CONTINUE', returned.stdout)


if __name__ == '__main__':
    unittest.main()
