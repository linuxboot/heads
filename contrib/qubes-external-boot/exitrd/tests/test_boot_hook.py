"""Boot-hook fault injection and isolated Linux mount checks.

Mock tests rewrite all machine paths into a TemporaryDirectory. Their mount,
archive and chroot programs are fakes, so they prove control flow only.

Namespace tests run mount/cpio/chroot with a synthetic payload containing only
the local shell and its libraries. The shared/read-only fixture observes dracut's
mount table just before cpio and can interrupt extraction with SIGTERM. The
temporary copy omits tmpfs noswap and its checks because Linux forbids noswap
in unprivileged user namespaces. These tests establish mount topology, not
noswap. They first create a separate user AND mount namespace, then make that
namespace private. No host mounts, devices, real initramfs, volumes or shutdown
programs are touched. They do not establish V56 boot/shutdown or memory erasure.
"""

import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock


HOOK = Path(__file__).resolve().parents[1] / "stage-exitrd.sh"
SYSTEM_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"


def run_hook_fixture(command, *, env, timeout, script=None):
    process = subprocess.Popen(
        command, env=env, start_new_session=True, text=True,
        stdin=subprocess.PIPE if script is not None else None,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        stdout, stderr = process.communicate(script, timeout=timeout)
    except BaseException:
        if process.returncode is None:
            try:
                # Only signal a group whose leader is still our waitable child.
                os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                os.killpg(process.pid, signal.SIGKILL)
            except (ChildProcessError, ProcessLookupError):
                pass
        try:
            process.communicate(timeout=5)
        finally:
            process.wait(timeout=5)
        raise
    finally:
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None:
                stream.close()
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def rewritten_hook(root, mock=False, unprivileged=False):
    source = HOOK.read_text()
    # Keep paths in the existing fixture environment, not interpolated into
    # Bash source; suffix globs remain outside the quoted prefix.
    for old, new in (
        ("/usr/lib/v56-exitrd", '"$FIXTURE/payload"'),
        ("/sys/fs/selinux", '"$FIXTURE/sys/fs/selinux"'),
        ("/proc/cmdline", '"$FIXTURE/proc/cmdline"'),
        (" /dev;", ' "$FIXTURE/dev";'),
        ("/dev/kmsg", '"$FIXTURE/dev/kmsg"'),
        ("-d /dev && ! -L /dev", '-d "$FIXTURE/dev" && ! -L "$FIXTURE/dev"'),
        (" -M /dev ", ' -M "$FIXTURE/dev" '),
        ("stage-exitrd /dev ", 'stage-exitrd "$FIXTURE/dev" '),
        ("/run", '"$FIXTURE/run"'),
    ):
        source = source.replace(old, new)
    if mock:
        source = source.replace("PATH=/usr/sbin:/usr/bin:/sbin:/bin", 'PATH="$FIXTURE/mockbin:/usr/bin:/bin"')
    if unprivileged:
        # Test-only accommodation for the kernel's user-namespace restriction.
        # Assert each replacement so a production change cannot silently weaken
        # unrelated guards in this temporary mount-topology test copy.
        for old, new, count in (
            ("size=1M,noswap,", "size=1M,", 1),
            ("size=256M,noswap,", "size=256M,", 1),
            (" && ,$opts, == *,noswap,*", "", 2),
        ):
            assert source.count(old) == count, old
            source = source.replace(old, new)
    copy = root / "hook.sh"
    copy.write_text(source)
    return copy


MOCK = r'''#!/usr/bin/python3
import json, os, shutil, signal, sys
from pathlib import Path
name = Path(sys.argv[0]).name
args = sys.argv[1:]
case = os.environ['CASE']
root = Path(os.environ['FIXTURE'])
run = root / 'run'
with (root / 'calls.jsonl').open('a') as stream:
    stream.write(json.dumps([name, *args]) + '\n')
statepath = root / 'mounts.json'
state = json.loads(statepath.read_text()) if statepath.exists() else {}
def save(): statepath.write_text(json.dumps(state))
def die(): sys.exit(1)
def holder(p): return Path(p).name.startswith('v56-exitrd-stage.')
if name == 'findmnt':
    path = args[-1]
    cols = args[1].split(',')
    if '-R' in args:
        if case == 'published_layout_unreadable' and '--task' in args and cols == ['VFS-OPTIONS', 'TARGET'] and path == str(run / 'initramfs'):
            (root / 'layout-query-failed').touch()
            print('rw', path)
            print('rw', path + '/log')
            die()
        matches = [dict(value, TARGET=key, **{'OPT-FIELDS': '', 'VFS-OPTIONS': value['OPTIONS']}) for key, value in state.items()
                   if key == path or key.startswith(path + '/')]
        if not matches: die()
        for value in matches:
            print(' '.join(str(value[c]) for c in cols))
        sys.exit(0)
    if path == str(run):
        data = dict(FSTYPE='ext4' if case == 'disk_run' else 'tmpfs', PROPAGATION=os.environ['RUN_PROPAGATION'])
    elif path in (str(root / 'dev'), str(root / 'payload')):
        data = dict(FSTYPE='devtmpfs' if path == str(root / 'dev') else 'ramfs',
                    PROPAGATION='shared' if case == 'only_shared' else 'private')
    else:
        if case == ('holder_query_fails' if holder(path) else 'mount_query_fails'): die()
        data = state[path]
    if path in (str(run), str(root / 'payload'), str(root / 'dev')):
        data['OPTIONS'] = 'ro' if path == str(root / 'payload') and case == 'payload_readonly' else 'rw'
    print(' '.join(data[c] for c in cols))
    if (case == 'partial_holder_probe' and holder(path)
            or case == 'partial_run_type' and path == str(run) and cols == ['FSTYPE']
            or case == 'partial_parent_probe' and path == str(run) and 'OPTIONS' in cols
            or case == 'partial_log_probe' and Path(path).name == 'log' and cols == ['PROPAGATION']):
        die()
elif name == 'unshare':
    # Simulate unavailable namespace creation without executing host mount commands.
    sys.exit('no isolated staging namespace')
elif name == 'mktemp':
    if case == 'payload_mktemp_fails' and str(root / 'payload') in args[-1]: die()
    os.execv('/usr/bin/mktemp', ['mktemp', *args])
elif name == 'mountpoint':
    if case == 'cleanup_probe_error' and 'v56-exitrd-stage.' in args[-1]: sys.exit(1)
    if case == 'initial_probe_error' and args[-1] == str(run / 'initramfs'): sys.exit(1)
    sys.exit(0 if args[-1] in state or
             (case == 'existing_mount' and args[-1] == str(run / 'initramfs')) else 32)
elif name == 'sha256sum':
    if case == 'archive_hash' and args[-1] == 'payload.sha256': die()
    if case == 'content_hash' and args[-1].endswith('SHA256SUMS'): die()
elif name == 'mount':
    target = args[-1]
    if '-t' in args:
        is_holder = holder(target)
        if case == ('holder_mount_fails' if is_holder else 'mount_fails'): die()
        opts = args[args.index('-o') + 1]
        if case == ('holder_missing_noswap' if is_holder else 'missing_noswap'):
            opts = opts.replace('noswap,', '')
        if case == ('holder_missing_nodev' if is_holder else 'missing_nodev'):
            opts = opts.replace('nodev,', '')
        if case == ('holder_missing_nosuid' if is_holder else 'missing_nosuid'):
            opts = opts.replace('nosuid,', '')
        if is_holder and case == 'holder_missing_noexec': opts = opts.replace('noexec,', '')
        if not is_holder and case == 'noexec': opts += ',noexec'
        propagation = os.environ['RUN_PROPAGATION'] if is_holder else state[str(Path(target).parent)]['PROPAGATION']
        if not is_holder and case == 'stage_shared': propagation = 'shared'
        state[target] = dict(FSTYPE='tmpfs', OPTIONS=opts, PROPAGATION=propagation, ID=11 if is_holder else 12,
                             **{'MAJ:MIN': '0:12', 'FSROOT': '/'})
    elif '--make-rprivate' in args:
        assert holder(target), 'Global propagation changes are forbidden'
        if case == 'holder_private_fails': die()
        state[target]['PROPAGATION'] = 'shared' if case == 'holder_still_shared' else 'private'
    elif '--make-private' in args:
        assert Path(target).name == 'log' or (case == 'busy_rejected_mount' and Path(target).name == 'payload')
        if case == 'log_private_fails': die()
        state[target]['PROPAGATION'] = 'shared' if case == 'log_still_shared' else 'private'
    elif '--bind' in args:
        if case == 'bind_fails': die()
        shutil.copytree(args[-2], target, dirs_exist_ok=True)
        state[target] = dict(FSTYPE='tmpfs', OPTIONS='rw', PROPAGATION=os.environ['RUN_PROPAGATION'], ID=13,
                             **{'MAJ:MIN': '0:1', 'FSROOT': '/initramfs/log'})
    elif '--move' in args:
        if case == 'move_fails': die()
        src, dst = map(Path, args[-2:])
        assert state[str(src.parent)]['PROPAGATION'] == 'private'
        assert state[str(src)]['PROPAGATION'] == 'private'
        for key in state:
            if key.startswith(str(src) + '/'):
                assert state[key]['PROPAGATION'] == 'private'
        if case == 'busy_rejected_mount' and dst.name == 'log':
            dst.rmdir()
            src.rename(dst)
            src.mkdir()
            state[str(dst)] = state.pop(str(src))
            save()
            sys.exit(0)
        dst.rename(root / 'covered-original')
        src.rename(dst)
        src.mkdir()
        if case in ('wrong_published_receipt', 'foreign_published_overmount', 'busy_rejected_mount', 'wrong_receipt_no_log'):
            (dst / '.v56-pending/READY').write_text('different fixture hash\n')
        for key in list(state):
            if key == str(src) or key.startswith(str(src) + '/'):
                state[str(dst) + key[len(str(src)):]] = state.pop(key)
        if case == 'foreign_published_overmount':
            dst.rename(root / 'covered-exitrd')
            dst.mkdir()
            (dst / 'foreign').write_text('keep')
        if case == 'foreign_log_no_original':
            log = dst / 'log'
            log.rename(root / 'covered-payload-log')
            log.mkdir()
            (log / 'foreign').write_text('keep')
            state[str(log)] = dict(ID=20, OPTIONS='rw', **{'MAJ:MIN': '0:20', 'FSROOT': '/'})
        if case == 'signal_during_move': os.kill(os.getppid(), signal.SIGHUP)
    else:
        raise AssertionError(args)
    save()
    if (case == 'signal_after_holder_mount' and '-t' in args and holder(target)
            or case == 'signal_after_payload_mount' and '-t' in args and not holder(target)
            or case == 'signal_after_log_bind' and '--bind' in args):
        os.kill(os.getppid(), signal.SIGTERM)
elif name == 'umount':
    target = args[-1]
    if case == 'umount_fails' or case == 'busy_rejected_mount' and target == str(run / 'initramfs'): die()
    if holder(target) and case == 'holder_cleanup_fails': die()
    if any(key.startswith(target + '/') for key in state): die()
    assert target in state
    del state[target]
    save()
    path = Path(target)
    if path == run / 'initramfs':
        path.rename(root / 'rejected-exitrd')
        (root / 'covered-original').rename(path)
        sys.exit(0)
    for child in path.iterdir():
        if child.is_dir() and not child.is_symlink(): shutil.rmtree(child)
        else: child.unlink()
elif name == 'cpio':
    if case == 'extract_fails': die()
    base = Path.cwd()
    for item in ['bin/sh', 'shutdown', 'usr/sbin/cryptsetup', 'usr/sbin/dmsetup']:
        if case == 'missing_tool' and item == 'usr/sbin/cryptsetup': continue
        dest = base / item
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text('#!/bin/sh\nexit 99\n')
        dest.chmod(0o700)
    (base / 'etc/v56-exitrd').mkdir(parents=True)
    (base / 'etc/v56-exitrd/SHA256SUMS').write_text('fixture\n')
    (base / 'etc/cmdline.d').mkdir()
    policy = 'rd.shell=1 rd.emergency=poweroff' if case == 'bad_policy' else 'rd.shell=0 rd.emergency=poweroff'
    (base / 'etc/cmdline.d/00-v56-exitrd.conf').write_text(policy + '\n')
    if case == 'log_symlink': (base / 'log').symlink_to(root / 'log-outside')
    else: (base / 'log').mkdir()
    if case == 'secret': (base / 'secret.key').write_text('FICTITIOUS ONLY')
    if case == 'umount_fails': die()
elif name == 'chroot':
    assert args[1:] == ['/bin/sh', '-c', ':'], args
    if case == 'shell_fails': die()
elif name == 'cp':
    if case in ('ready_copy_fails', 'cleanup_probe_error'): die()
    shutil.copyfile(args[-2], args[-1])
    if case == 'wrong_staged_receipt':
        Path(args[-1]).write_text('different fixture hash\n')
else:
    raise AssertionError(name)
'''


class BootHookTests(unittest.TestCase):
    def assert_no_stage(self, root):
        for parent in ("run", "payload", "dev"):
            self.assertEqual(list((root / parent).glob("v56-exitrd-stage.*")), [])

    def run_hook(self, case="success", cmdline="quiet root=UUID=FICTITIOUS", propagation="shared"):
        temporary = tempfile.TemporaryDirectory(prefix="v56 hook's inert-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        for directory in ("run/initramfs/log", "proc", "sys/fs/selinux", "dev", "payload", "mockbin"):
            (root / directory).mkdir(parents=True)
        (root / "run/initramfs/log/boot.log").write_text("fictitious boot log\n")
        (root / "run/initramfs/.need_shutdown").touch()
        (root / "proc/cmdline").write_text(cmdline + "\n")
        (root / "payload/payload.sha256").write_text("fixture hash\n")
        (root / "payload/payload.cpio").write_text("not an archive; mock only\n")
        if case == "selinux": (root / "sys/fs/selinux/enforce").write_text("0\n")
        if case == "existing_shutdown": (root / "run/initramfs/shutdown").write_text("DO NOT CHANGE")
        if case == "unexpected_existing": (root / "run/initramfs/unrelated").write_text("DO NOT CHANGE")
        if case in ("no_existing_log", "wrong_receipt_no_log", "foreign_log_no_original"): shutil.rmtree(root / "run/initramfs/log")
        mock = root / "mockbin/mock"
        mock.write_text(MOCK)
        mock.chmod(0o700)
        for name in ("unshare", "mktemp", "findmnt", "mountpoint", "sha256sum", "mount", "umount", "cpio", "chroot", "cp"):
            (root / "mockbin" / name).symlink_to("mock")
        copy = rewritten_hook(root, mock=True)
        caller = r"""set -eu
umask 022
trap 'printf "CALLER_TRAP\n"' EXIT
printf 'CALLER_BEFORE:%s\n' "$-"
. "$1"
printf 'CALLER_CONTINUED:%s:%s\n' "$-" "$(umask)"
"""
        result = run_hook_fixture(
            ["/bin/bash", "-c", caller, "inert-hook-test", str(copy)],
            env={**os.environ, "CASE": case, "FIXTURE": str(root), "RUN_PROPAGATION": propagation},
            timeout=15,
        )
        calls_path = root / "calls.jsonl"
        calls = [json.loads(line) for line in calls_path.read_text().splitlines()] if calls_path.exists() else []
        self.assertEqual(result.returncode, 0, result.stderr)
        before = re.search(r"^CALLER_BEFORE:([a-zA-Z]+)$", result.stdout, re.M)
        self.assertIsNotNone(before, result.stdout)
        self.assertIn("e", before[1])
        self.assertIn("u", before[1])
        self.assertIn("CALLER_CONTINUED:" + before[1] + ":0022", result.stdout.splitlines())
        self.assertTrue(result.stdout.endswith("CALLER_TRAP\n"), result.stdout)
        return root, result, calls

    def test_timeout_stops_worker_before_fixture_cleanup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            worker = ('import fcntl, sys\n'
                      'from pathlib import Path\n'
                      'root = Path(sys.argv[1])\n'
                      'with (root / "held").open() as held, (root / "gate").open() as gate:\n'
                      '    fcntl.flock(held, fcntl.LOCK_EX)\n'
                      '    (root / "started").touch()\n'
                      '    fcntl.flock(gate, fcntl.LOCK_SH)\n')
            hook = root / 'hook.sh'
            hook.write_text(shlex.join([sys.executable, '-I', '-c', worker, directory]) + ' &\nwait "$!"\n')
            communicate = subprocess.Popen.communicate
            first_call = True

            def expire_after_worker_starts(process, input=None, timeout=None):
                nonlocal first_call
                if first_call:
                    first_call = False
                    deadline = time.monotonic() + 5
                    while not (root / 'started').exists():
                        if time.monotonic() >= deadline:
                            self.fail('fixture worker did not acquire the test lock')
                        time.sleep(.01)
                    timeout = 0
                return communicate(process, input, timeout)

            # Closing the gate also releases the worker if the assertion fails.
            with (root / 'gate').open('w') as gate, (root / 'held').open('w') as held:
                fcntl.flock(gate, fcntl.LOCK_EX)
                with mock.patch(__name__ + '.rewritten_hook', return_value=hook), \
                        mock.patch.object(subprocess.Popen, 'communicate', expire_after_worker_starts), \
                        self.assertRaises(subprocess.TimeoutExpired):
                    self.run_hook()
                fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_publishes_complete_payload_under_shared_private_and_slave_run(self):
        for propagation in ("shared", "private", "slave", "shared,slave"):
            with self.subTest(propagation=propagation):
                root, result, calls = self.run_hook(propagation=propagation)
                published = root / "run/initramfs"
                self.assertEqual((published / "log/boot.log").read_text(), "fictitious boot log\n")
                self.assertTrue((published / "etc/v56-exitrd/READY").is_file())
                self.assertFalse((published / ".need_shutdown").exists())
                self.assertIn("READY:", (root / "dev/kmsg").read_text())
                self.assertEqual(result.stderr, "")
                self.assert_no_stage(root)
                propagation_calls = [c for c in calls if c[0] == "mount" and c[1].startswith("--make-")]
                self.assertEqual([c[1] for c in propagation_calls], ["--make-rprivate", "--make-private"])
                self.assertFalse(any(c[-1] in (str(root / "run"), str(root / "run/initramfs/log"), "/") for c in propagation_calls))
                state = json.loads((root / "mounts.json").read_text())
                self.assertEqual(set(state), {str(published), str(published / "log")})

    def test_shared_run_skips_unusable_parent_and_reports_namespace_failure(self):
        for case in ('payload_readonly', 'payload_mktemp_fails', 'only_shared'):
            with self.subTest(case=case):
                root, result, calls = self.run_hook(case, propagation='shared')
                if case == 'only_shared':
                    self.assertIn('NOT READY', result.stderr)
                    self.assertTrue(any(c[0] == 'unshare' for c in calls))
                    self.assertFalse(any(c[0] == 'mount' for c in calls))
                    self.assertTrue((root / 'run/initramfs/.need_shutdown').is_file())
                else:
                    self.assertEqual(result.stderr, '')
                    holder = next(Path(c[-1]) for c in calls if c[:2] == ['mount', '-t'])
                    self.assertEqual(holder.parent, root / 'dev')
                    self.assertTrue((root / 'run/initramfs/etc/v56-exitrd/READY').is_file())
                self.assertEqual((root / 'run/initramfs/log/boot.log').read_text(), 'fictitious boot log\n')
                self.assert_no_stage(root)

    def test_signal_after_mount_before_bookkeeping_cleans_private_mounts(self):
        for case in ('signal_after_holder_mount', 'signal_after_payload_mount',
                     'signal_after_log_bind'):
            with self.subTest(case=case):
                root, result, calls = self.run_hook(case)
                self.assertIn('NOT READY', result.stderr)
                self.assertNotIn('cleanup incomplete', result.stderr)
                self.assertEqual(json.loads((root / 'mounts.json').read_text()), {})
                self.assert_no_stage(root)
                self.assertEqual((root / 'run/initramfs/log/boot.log').read_text(),
                                 'fictitious boot log\n')
                self.assertTrue((root / 'run/initramfs/.need_shutdown').exists())
                self.assertFalse(any(call[:2] == ['mount', '--move'] for call in calls))

    def test_mount_probes_reject_plausible_output_followed_by_failure(self):
        for case, reason in (('partial_run_type', 'is not tmpfs'),
                             ('partial_holder_probe', 'staging parent could not be verified'),
                             ('partial_log_probe', 'retained boot log propagation not verified')):
            with self.subTest(case=case):
                root, result, calls = self.run_hook(case)
                self.assertIn('NOT READY', result.stderr)
                self.assertIn(reason, result.stderr)
                self.assertFalse(any(call[:2] == ['mount', '--move'] for call in calls))
                self.assertTrue((root / 'run/initramfs/.need_shutdown').exists())
                self.assert_no_stage(root)

    def test_failed_parent_probe_falls_back_to_another_private_ram_mount(self):
        root, result, calls = self.run_hook('partial_parent_probe', propagation='private')
        self.assertNotIn('NOT READY', result.stderr)
        first_mount = next(Path(c[-1]) for c in calls if c[:2] == ['mount', '-t'])
        self.assertEqual(first_mount.parent, root / 'payload')
        self.assertTrue((root / 'run/initramfs/etc/v56-exitrd/READY').is_file())

    def test_initial_mount_probe_error_preserves_stock_environment(self):
        root, result, calls = self.run_hook("initial_probe_error")
        self.assertIn("NOT READY", result.stderr)
        self.assertFalse(any(c[0] in ("mount", "umount") for c in calls))
        target = root / "run/initramfs"
        self.assertTrue((target / ".need_shutdown").exists())
        self.assertEqual((target / "log/boot.log").read_text(), "fictitious boot log\n")

    def test_known_mounts_are_cleaned_after_probe_error(self):
        root, result, calls = self.run_hook("cleanup_probe_error")
        self.assertIn("NOT READY", result.stderr)
        self.assertEqual(json.loads((root / "mounts.json").read_text()), {})
        target = root / "run/initramfs"
        self.assertEqual((target / "log/boot.log").read_text(), "fictitious boot log\n")
        self.assertFalse((target / "etc/v56-exitrd/READY").exists())
        self.assertFalse(any(c[:2] == ["mount", "--move"] for c in calls))

    def test_cleanup_never_follows_a_rejected_payload_log_symlink(self):
        root, result, calls = self.run_hook('log_symlink')
        self.assertIn('NOT READY', result.stderr)
        self.assertFalse(any(call[0] in ('mountpoint', 'umount') and
                             'v56-exitrd-stage.' in call[-1] and
                             call[-1].endswith('/log') for call in calls),
                         'cleanup must not follow the rejected archive symlink')
        self.assert_no_stage(root)
        self.assertEqual((root / 'run/initramfs/log/boot.log').read_text(),
                         'fictitious boot log\n')

    def test_failure_cases_never_publish_and_keep_original(self):
        for case in (
            "disk_run", "selinux", "existing_mount", "existing_shutdown", "unexpected_existing", "archive_hash",
            "holder_mount_fails", "holder_private_fails", "holder_query_fails", "holder_still_shared",
            "holder_missing_noswap", "holder_missing_nodev", "holder_missing_nosuid", "holder_missing_noexec",
            "mount_fails", "mount_query_fails", "missing_noswap", "missing_nodev", "missing_nosuid", "noexec", "stage_shared",
            "extract_fails", "content_hash", "missing_tool", "secret", "log_symlink", "bad_policy", "shell_fails",
            "bind_fails", "log_private_fails", "log_still_shared", "ready_copy_fails", "move_fails", "umount_fails",
        ):
            with self.subTest(case=case):
                root, result, calls = self.run_hook(case)
                target = root / "run/initramfs"
                self.assertEqual((target / "log/boot.log").read_text(), "fictitious boot log\n")
                self.assertTrue((target / ".need_shutdown").exists())
                self.assertFalse((target / "etc/v56-exitrd/READY").exists())
                self.assertIn("NOT READY", result.stderr)
                if case != "move_fails":
                    self.assertFalse(any(call[:2] == ["mount", "--move"] for call in calls))
                if case != "umount_fails":
                    self.assert_no_stage(root)

    def test_debug_overrides_and_quoted_names_are_rejected_before_mount(self):
        for token in (
            "rd.break", "rd.break=shutdown", "rdbreak", "rdbreak=shutdown", "rd.shell=1", "rd.shell",
            "rdshell", "rdshell=1", "rd.emergency=halt", "rd.emergency", '"rd.break=shutdown"', '"rd.shell"=1', "'rd.shell=1'",
            'unrelated="two words"', "unrelated='two words'",
        ):
            with self.subTest(token=token):
                root, result, calls = self.run_hook(cmdline="quiet " + token)
                self.assertIn("NOT READY", result.stderr)
                self.assertFalse(any(call[0] == "mount" for call in calls))
                self.assertTrue((root / "run/initramfs/.need_shutdown").exists())

    def test_failed_publication_unbinds_log_then_payload_then_parent(self):
        root, result, calls = self.run_hook("move_fails")
        unmounts = [Path(call[1]) for call in calls if call[0] == "umount"]
        self.assertEqual(len(unmounts), 3)
        self.assertEqual(unmounts[0], unmounts[1] / "log")
        self.assertEqual(unmounts[1], unmounts[2] / "payload")
        self.assertIn("NOT READY", result.stderr)

    def test_dracut_reports_mismatched_receipt_after_worker_publication(self):
        root, result, calls = self.run_hook("wrong_published_receipt")
        self.assertTrue(any(c[:2] == ["mount", "--move"] for c in calls))
        self.assertIn("NOT READY", result.stderr)
        self.assertIn("READY record differs", result.stderr)
        target = root / "run/initramfs"
        self.assertFalse((target / "shutdown").exists())
        self.assertFalse((target / "bin/sh").exists())
        self.assertTrue((target / ".need_shutdown").is_file())
        self.assertEqual((target / "log/boot.log").read_text(), "fictitious boot log\n")
        self.assertEqual(json.loads((root / "mounts.json").read_text()), {})
        self.assert_no_stage(root)

    def test_wrong_published_receipt_without_retained_log_restores_stock_tree(self):
        root, result, calls = self.run_hook("wrong_receipt_no_log")
        target = root / "run/initramfs"
        self.assertIn("original shutdown directory restored", result.stderr)
        self.assertFalse((target / "shutdown").exists())
        self.assertTrue((target / ".need_shutdown").is_file())
        self.assertFalse((target / "log").exists())
        self.assertFalse(any(c[:2] == ["mount", "--bind"] for c in calls))

    def test_busy_rejected_mount_keeps_logs_without_requesting_stock_restore(self):
        root, result, calls = self.run_hook("busy_rejected_mount")
        target = root / "run/initramfs"
        self.assertIn("could not safely restore", result.stderr)
        self.assertFalse((target / "shutdown").exists())
        self.assertFalse((target / "bin/sh").exists())
        self.assertFalse((target / ".need_shutdown").exists())
        self.assertEqual((target / "log/boot.log").read_text(), "fictitious boot log\n")
        self.assertEqual(set(json.loads((root / "mounts.json").read_text())), {str(target), str(target / "log")})

    def test_replacement_of_empty_payload_log_rejects_matching_receipt(self):
        root, result, calls = self.run_hook("foreign_log_no_original")
        target = root / "run/initramfs"
        self.assertIn("NOT READY", result.stderr)
        self.assertEqual((target / "log/foreign").read_text(), "keep")
        self.assertFalse((target / "shutdown").exists())
        self.assertFalse((target / "etc/v56-exitrd/READY").exists())
        self.assertFalse(any(c[0] == "umount" and str(target) in c[-1] for c in calls))

    def test_receipt_mismatch_never_unmounts_a_foreign_replacement(self):
        root, result, calls = self.run_hook("foreign_published_overmount")
        target = root / "run/initramfs"
        self.assertIn("NOT READY", result.stderr)
        self.assertEqual((target / "foreign").read_text(), "keep")
        rejected = root / "covered-exitrd"
        self.assertFalse((rejected / "shutdown").exists())
        self.assertFalse((rejected / "bin/sh").exists())
        self.assertFalse((rejected / ".need_shutdown").exists())
        self.assertFalse(any(c[0] == "umount" and str(target) in c[-1] for c in calls))

    def test_wrong_staged_receipt_preserves_stock_shutdown_marker(self):
        root, result, calls = self.run_hook("wrong_staged_receipt")
        target = root / "run/initramfs"
        self.assertFalse(any(c[:2] == ["mount", "--move"] for c in calls))
        self.assertTrue((target / ".need_shutdown").is_file())
        self.assertEqual((target / "log/boot.log").read_text(), "fictitious boot log\n")
        self.assertFalse((target / "bin/sh").exists())
        self.assertFalse((target / "shutdown").exists())
        self.assertEqual(json.loads((root / "mounts.json").read_text()), {})
        self.assert_no_stage(root)
        self.assertIn("NOT READY", result.stderr)

    def test_no_existing_log_needs_no_bind(self):
        root, result, calls = self.run_hook("no_existing_log")
        self.assertEqual(result.stderr, "")
        self.assertFalse(any(call[:2] == ["mount", "--bind"] for call in calls))
        self.assertTrue((root / "run/initramfs/etc/v56-exitrd/READY").is_file())

    def test_unreadable_published_mount_list_cannot_announce_ready(self):
        root, result, _ = self.run_hook("published_layout_unreadable")
        self.assertIn("NOT READY", result.stderr)
        self.assertTrue((root / "layout-query-failed").is_file())
        self.assertFalse((root / "run/initramfs/shutdown").exists())

    def test_catchable_signal_at_publication_does_not_unmount_ready_exitrd(self):
        root, result, calls = self.run_hook("signal_during_move")
        self.assertEqual(result.stderr, "")
        self.assertTrue((root / "run/initramfs/etc/v56-exitrd/READY").is_file())
        self.assertFalse(any(call[0] == "umount" and "/initramfs" in call[-1] for call in calls))

    def test_failed_parent_cleanup_reports_warning_but_keeps_complete_exitrd(self):
        root, result, calls = self.run_hook("holder_cleanup_fails")
        self.assertIn("staging cleanup incomplete", result.stderr)
        self.assertNotIn("NOT READY", result.stderr)
        self.assertTrue((root / "run/initramfs/etc/v56-exitrd/READY").is_file())
        self.assertEqual((root / "run/initramfs/log/boot.log").read_text(), "fictitious boot log\n")
        self.assertFalse(any(call[0] == "umount" and "/initramfs" in call[-1] for call in calls))


class IsolatedMountTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tools = {}
        for program in ("unshare", "mount", "umount", "findmnt", "mountpoint", "chroot", "cpio", "ldd"):
            executable = shutil.which(program, path=SYSTEM_PATH)
            if not executable: raise unittest.SkipTest(f"{program} unavailable")
            cls.tools[program] = executable
        with tempfile.TemporaryDirectory(prefix="v56-mount-probe-") as target:
            probe = subprocess.run(
                [cls.tools["unshare"], "--user", "--map-root-user", "--mount", "--propagation", "private",
                 cls.tools["mount"], "-t", "tmpfs", "-o", "size=1M", "tmpfs", target],
                capture_output=True, text=True, timeout=10,
            )
        if probe.returncode:
            raise unittest.SkipTest("isolated tmpfs mount unavailable: " + probe.stderr.strip())

    def make_payload(self, root, corrupt=False):
        source = root / "synthetic-source"
        for directory in ("usr/bin", "usr/sbin", "etc/v56-exitrd", "etc/cmdline.d", "log"):
            (source / directory).mkdir(parents=True)
        (source / "bin").symlink_to("usr/bin")
        shutil.copyfile(Path("/bin/sh").resolve(), source / "usr/bin/shell")
        (source / "usr/bin/shell").chmod(0o755)
        (source / "usr/bin/sh").symlink_to("shell")
        libraries = subprocess.run([self.tools["ldd"], "/bin/sh"], capture_output=True, text=True, check=True, timeout=10).stdout
        for filename in set(re.findall(r"/[^\s()]+", libraries)):
            origin = Path(filename)
            destination = source / filename.lstrip("/")
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(origin.resolve(), destination)
            destination.chmod(0o755)
        for filename in ("shutdown", "usr/sbin/cryptsetup", "usr/sbin/dmsetup"):
            target = source / filename
            target.write_text("#!/bin/sh\nexit 99\n")
            target.chmod(0o755)
        (source / "etc/cmdline.d/00-v56-exitrd.conf").write_text("rd.shell=0 rd.emergency=poweroff\n")
        checksums = "".join(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(source)}\n"
                            for p in sorted(source.rglob("*")) if p.is_file())
        (source / "etc/v56-exitrd/SHA256SUMS").write_text(checksums)
        if corrupt: (source / "shutdown").write_text("#!/bin/sh\nexit 98\n")
        names = ["."] + [str(p.relative_to(source)) for p in sorted(source.rglob("*"))]
        archive = subprocess.run(
            [self.tools["cpio"], "--create", "--format=newc", "--owner=0:0", "--null", "--quiet"], cwd=source,
            input=("\0".join(names) + "\0").encode(), capture_output=True, check=True, timeout=10,
        ).stdout
        (root / "payload/payload.cpio").write_bytes(archive)
        (root / "payload/payload.sha256").write_text(hashlib.sha256(archive).hexdigest() + "  payload.cpio\n")

    def run_namespace(self, propagation, corrupt=False, fault="", leftover_parent="run", shared_readonly=False,
                      interrupt_extraction=False, published_fault="", stock_marker=True):
        # findmnt -r escapes whitespace in mount targets. Production uses the
        # literal /run/initramfs; its substitute must also be an unescaped path.
        with tempfile.TemporaryDirectory(prefix="v56-hook-namespace-", dir="/tmp") as temporary:
            root = Path(temporary)
            for directory in ("run", "peer", "proc", "sys/fs/selinux", "dev", "payload"):
                (root / directory).mkdir(parents=True)
            (root / "proc/cmdline").write_text("quiet root=UUID=FICTITIOUS\n")
            self.make_payload(root, corrupt)
            hook = rewritten_hook(root, unprivileged=True)
            if shared_readonly:
                # Inspect the original dracut namespace while the staging mounts still
                # exist. A check after cleanup alone could miss a transient leak.
                shim = root / "bin/cpio"
                shim.parent.mkdir()
                shim.write_text("""#!/bin/bash
set -eu
mountpoint -q "$PWD"
mounts=$(findmnt --task "$DRACUT_PID" -rn -o TARGET)
if [[ $mounts == *"/v56-exitrd-stage."* ]]; then
    echo 'Staging mount reached dracut before publication' >&2
    exit 1
fi
touch "$FIXTURE/observed-extraction"
if [[ $INTERRUPT_EXTRACTION == 1 ]]; then
    # The worker recorded its own PID in mount(); cpio may have a subshell
    # parent. Let real cpio succeed so only cancellation can prevent publishing.
    read -r worker < "$FIXTURE/observed-worker"
    kill -TERM "$worker"
fi
exec "$REAL_CPIO" "$@"
""")
                shim.chmod(0o755)
                hook.write_text(hook.read_text().replace("PATH=/usr/sbin:/usr/bin:/sbin:/bin",
                                                         'PATH="$FIXTURE/bin:/usr/sbin:/usr/bin:/sbin:/bin"'))
            script = r'''
set -eu
# Do not proceed to ANY mount unless isolation is established first.
[[ $(readlink /proc/self/ns/mnt) != "$OUTER_MOUNT_NS" ]]
[[ $(readlink /proc/self/ns/user) != "$OUTER_USER_NS" ]]
[[ $(findmnt -nro PROPAGATION -T /) == private ]]
mount -t tmpfs -o size=32M,nodev,nosuid tmpfs "$FIXTURE/run"
mount -t tmpfs -o size=2M,nodev,nosuid tmpfs "$FIXTURE/dev"
if [[ $SHARED_READONLY == 1 ]]; then
    mount --make-shared "$FIXTURE/dev"
    mount --bind "$FIXTURE/payload" "$FIXTURE/payload"
    mount -o remount,bind,ro "$FIXTURE/payload"
    [[ ,$(findmnt -nro OPTIONS -M "$FIXTURE/payload"), == *,ro,* ]]
fi
export DRACUT_PID=$BASHPID
if [[ $PROPAGATION == shared ]]; then
    mount --make-shared "$FIXTURE/run"
    mount --bind "$FIXTURE/run" "$FIXTURE/peer"
fi
# Check the peer immediately after the first real mount. Later cleanup
# can remove propagated replicas and hide this transient leak.
mount() {
    command mount "$@" || return
    local target=${!#}
    if [[ $PROPAGATION == shared && $1 == -t && $target == */v56-exitrd-stage.* &&
          $target != */payload ]]; then
        echo "$BASHPID" > "$FIXTURE/observed-worker"
        if mountpoint -q "$FIXTURE/peer/$(basename "$target")"; then
            touch "$FIXTURE/saw-propagated-staging-mount"
        fi
    fi
    if [[ $PUBLISHED_FAULT == log_probe_* && $1 == --move && $target == "$FIXTURE/run/initramfs/log" ]]; then
        touch "$FIXTURE/moved-stock-log" || return
    fi
    if [[ $1 == --move && $target == "$FIXTURE/run/initramfs" ]]; then
        # The mount is visible before the acceptance checks. No systemd entry
        # point, stock shell, or readiness receipt may be usable yet.
        [[ ! -x $target/shutdown && ! -x $target/bin/sh && ! -e $target/etc/v56-exitrd/READY ]] || return 1
        if [[ $PUBLISHED_FAULT == caller_noexec ]]; then
            nsenter --target "$DRACUT_PID" --mount bash -ec '
                mount -o remount,bind,rw,nosuid,nodev,noexec "$1"
                [[ ,$(findmnt -nro VFS-OPTIONS -M "$1"), == *,noexec,* ]]
            ' inject "$target" || return
            [[ ,$(findmnt -nro VFS-OPTIONS -M "$target"), != *,noexec,* ]] || return 1
            touch "$FIXTURE/caller-only-noexec" || return
        fi
        if [[ $PUBLISHED_FAULT == readonly_busy* ]]; then
            command mount -o remount,bind,ro "$target" || return
            [[ ,$(findmnt -nro OPTIONS -M "$target"), == *,ro,* ]] || return 1
            touch "$FIXTURE/readonly-root" || return
        fi
        # A foreign child mount must fail even with a matching READY record.
        if [[ $PUBLISHED_FAULT == wrong_receipt || $PUBLISHED_FAULT == busy_root ||
              $PUBLISHED_FAULT == foreign_root || $PUBLISHED_FAULT == log_probe_* ]]; then
            echo 'rejected' > "$target/.v56-pending/READY" || return
            touch "$FIXTURE/published-bad-receipt" || return
        fi
        if [[ $PUBLISHED_FAULT == foreign_* ]]; then
            # This overmount exists only in dracut's private copy of the
            # published tree. The isolated worker still sees its own mount IDs.
            nsenter --target "$DRACUT_PID" --mount bash -c '
                set -eu
                mount --make-rprivate "$1"
                dest=$1
                case $2 in
                    foreign_log) dest=$1/log ;;
                    foreign_usr) dest=$1/usr; [[ -x $dest/sbin/cryptsetup ]] ;;
                esac
                mount -t tmpfs -o size=1M tmpfs "$dest"
                echo preserve > "$dest/foreign"
                if [[ $2 == foreign_usr ]]; then
                    cmp "$FIXTURE/payload/payload.sha256" "$1/.v56-pending/READY"
                    [[ ! -e $dest/sbin/cryptsetup ]]
                fi
                if [[ $2 == foreign_root ]]; then
                    mkdir -p "$dest/etc/v56-exitrd" "$dest/bin"
                    cp "$FIXTURE/payload/payload.sha256" "$dest/etc/v56-exitrd/READY"
                    echo foreign-shell > "$dest/bin/sh"
                    echo foreign-shutdown > "$dest/shutdown"
                fi
            ' inject "$target" "$PUBLISHED_FAULT" || return
            if [[ $PUBLISHED_FAULT == foreign_usr ]]; then
                if [[ $SHARED_READONLY == 1 ]]; then
                    [[ -x $target/usr/sbin/cryptsetup ]] || return 1
                else
                    [[ -f $target/usr/foreign ]] || return 1
                fi
                touch "$FIXTURE/observed-usr-overlay" || return
            fi
        fi
    fi
    return 0
}
export -f mount
umount() {
    if [[ ( $PUBLISHED_FAULT == busy_root || $PUBLISHED_FAULT == readonly_busy* ) && ${!#} == "$FIXTURE/run/initramfs" ]]; then
        # The kernel must refuse an ordinary unmount while our cwd holds it.
        (cd "$FIXTURE/run/initramfs" && command umount "$@") || {
            touch "$FIXTURE/root-unmount-failed"
            return 1
        }
    elif [[ $PUBLISHED_FAULT == log_probe_* && ${!#} == "$FIXTURE/run/initramfs/log" ]]; then
        command umount "$@" || return
        touch "$FIXTURE/log-unbound" || return
        if [[ $PUBLISHED_FAULT == log_probe_foreign ]]; then
            nsenter --target "$DRACUT_PID" --mount bash -ec '
                mount --make-rprivate "$1"
                # The underlying directory still has the same inode. Only
                # the dracut mount tree reveals the competing bind.
                mount --bind "$1/log" "$1/log"
                echo preserve > "$1/log/foreign"
            ' inject "$FIXTURE/run/initramfs" || return
        fi
    else
        command umount "$@"
    fi
}
export -f umount
findmnt() {
    if [[ $PUBLISHED_FAULT == readonly_busy && " $* " == *' VFS-OPTIONS,TARGET '* ]]; then
        return 1
    fi
    if [[ -e $FIXTURE/log-unbound && ${!#} == "$FIXTURE/run/initramfs" &&
          ( ! -e $FIXTURE/failed-probe || $PUBLISHED_FAULT == log_probe_persistent ) ]]; then
        touch "$FIXTURE/failed-probe" || return
        # A failed query can still print a valid-looking partial result.
        if [[ $PUBLISHED_FAULT == log_probe_persistent ]]; then command findmnt "$@"; fi
        return 1
    fi
    command findmnt "$@"
}
export -f findmnt
[[ $(findmnt -nro PROPAGATION -M "$FIXTURE/run") == "$PROPAGATION" ]]
mkdir -p "$FIXTURE/run/initramfs/log"
printf 'original boot log\n' > "$FIXTURE/run/initramfs/log/boot.log"
[[ $STOCK_MARKER == 0 ]] || touch "$FIXTURE/run/initramfs/.need_shutdown"
log_inode=$(stat -Lc '%d:%i' "$FIXTURE/run/initramfs/log")
if [[ $PUBLISHED_FAULT == log_probe_* ]]; then exec {stock_log_fd}<"$FIXTURE/run/initramfs/log"; fi
umask 022
. "$FIXTURE/hook.sh"
unset -f findmnt
if [[ $PROPAGATION == shared ]]; then
    [[ -s $FIXTURE/observed-worker ]] || { echo 'Staging observer never ran' >&2; exit 1; }
fi
[[ ! -e $FIXTURE/saw-propagated-staging-mount ]] || { echo 'Staging propagated to peer' >&2; exit 1; }
# Inject bad postconditions while preserving the other checked contents.
if [[ $FAULT == unexpected_mount ]]; then
    mount --bind "$FIXTURE/run/initramfs" "$FIXTURE/run/initramfs"
fi
if [[ $FAULT == leftover_stage ]]; then
    mkdir "$FIXTURE/$LEFTOVER_PARENT/v56-exitrd-stage.injected"
fi
[[ $(umask) == 0022 ]]
[[ $(findmnt -nro PROPAGATION -M "$FIXTURE/run") == "$PROPAGATION" ]]
if [[ $PUBLISHED_FAULT == foreign_* ]]; then
    dest=$FIXTURE/run/initramfs
    case $PUBLISHED_FAULT in
        foreign_log) dest=$dest/log ;;
        foreign_usr)
            [[ -f $FIXTURE/observed-usr-overlay ]]
            dest=$dest/usr
            [[ ! -e $dest/sbin/cryptsetup ]]
            ;;
    esac
    [[ $(cat "$dest/foreign") == preserve ]]
    if [[ $PUBLISHED_FAULT == foreign_root ]]; then
        [[ $(cat "$dest/bin/sh") == foreign-shell && $(cat "$dest/shutdown") == foreign-shutdown ]]
        cmp -s "$FIXTURE/payload/payload.sha256" "$dest/etc/v56-exitrd/READY"
    fi
    # Only the test releases its competing mount; inspect the layer beneath it.
    command umount "$dest"
    if [[ $PUBLISHED_FAULT == foreign_usr ]]; then
        [[ -x $dest/sbin/cryptsetup ]]
    fi
fi
if [[ $PUBLISHED_FAULT == log_probe_* ]]; then
    [[ -e $FIXTURE/failed-probe && -e $FIXTURE/published-bad-receipt ]]
fi
if [[ $PUBLISHED_FAULT == log_probe_foreign || $PUBLISHED_FAULT == log_probe_persistent ]]; then
    [[ ! -e $FIXTURE/moved-stock-log ]]
    if [[ $PUBLISHED_FAULT == log_probe_foreign ]]; then
        [[ $(cat "$FIXTURE/run/initramfs/log/foreign") == preserve ]]
        command umount "$FIXTURE/run/initramfs/log"
    fi
    if mountpoint -q "$FIXTURE/run/initramfs/log"; then exit 1; fi
    [[ $(cat "/proc/self/fd/$stock_log_fd/boot.log") == 'original boot log' ]]
else
    if [[ $PUBLISHED_FAULT == log_probe_once ]]; then [[ -e $FIXTURE/moved-stock-log ]]; fi
    [[ $(stat -Lc '%d:%i' "$FIXTURE/run/initramfs/log") == "$log_inode" ]]
    [[ $(cat "$FIXTURE/run/initramfs/log/boot.log") == 'original boot log' ]]
fi
if [[ $SHARED_READONLY == 1 ]]; then
    [[ -f $FIXTURE/observed-extraction ]] || { echo 'Never reached extraction' >&2; exit 1; }
    [[ $(findmnt -nro PROPAGATION -M "$FIXTURE/dev") == shared ]]
fi
if [[ $PUBLISHED_FAULT == readonly_busy* ]]; then
    [[ -f $FIXTURE/readonly-root && -f $FIXTURE/root-unmount-failed ]]
fi
if [[ $PUBLISHED_FAULT == foreign_* || $PUBLISHED_FAULT == busy_root ||
      $PUBLISHED_FAULT == readonly_busy* || $PUBLISHED_FAULT == log_probe_* ]]; then
    mountpoint -q "$FIXTURE/run/initramfs"
    [[ ! -e $FIXTURE/run/initramfs/shutdown && ! -e $FIXTURE/run/initramfs/bin/sh ]] || {
        echo 'Rejected payload still has a shutdown entry point' >&2
        exit 1
    }
    [[ ! -e $FIXTURE/run/initramfs/etc/v56-exitrd/READY ]]
    [[ ! -e $FIXTURE/run/initramfs/.need_shutdown ]] || {
        echo 'Stock restore would extract into the rejected shutdown payload' >&2
        exit 1
    }
elif [[ $CORRUPT == 1 || $INTERRUPT_EXTRACTION == 1 || $PUBLISHED_FAULT == wrong_receipt || $PUBLISHED_FAULT == caller_noexec ]]; then
    if [[ $PUBLISHED_FAULT == caller_noexec ]]; then [[ -f $FIXTURE/caller-only-noexec ]]; fi
    if [[ $PUBLISHED_FAULT == wrong_receipt && ! -f $FIXTURE/published-bad-receipt ]]; then
        echo 'Receipt mismatch was never injected after publication' >&2
        exit 1
    fi
    if mountpoint -q "$FIXTURE/run/initramfs"; then
        printf 'Unexpected mounted shutdown environment\n' >&2
        exit 1
    fi
    [[ -f $FIXTURE/run/initramfs/.need_shutdown ]]
    if [[ $PUBLISHED_FAULT == wrong_receipt && $PROPAGATION == shared ]]; then
        ! mountpoint -q "$FIXTURE/peer/initramfs" || exit 1
        [[ -f $FIXTURE/peer/initramfs/.need_shutdown && ! -e $FIXTURE/peer/initramfs/shutdown ]]
    fi
    [[ ! -e $FIXTURE/run/initramfs/bin/sh ]]
    [[ ! -e $FIXTURE/run/initramfs/shutdown ]]
else
    mountpoint -q "$FIXTURE/run/initramfs"
    mountpoint -q "$FIXTURE/run/initramfs/log"
    read -r fs opts < <(findmnt -nro FSTYPE,OPTIONS -M "$FIXTURE/run/initramfs")
    [[ $fs == tmpfs && ,$opts, != *,noexec,* ]]
    cmp "$FIXTURE/run/initramfs/etc/v56-exitrd/READY" "$FIXTURE/payload/payload.sha256"
    [[ ! -e $FIXTURE/run/initramfs/.need_shutdown ]]
    [[ -x $FIXTURE/run/initramfs/shutdown && -x $FIXTURE/run/initramfs/bin/sh ]]
    chroot "$FIXTURE/run/initramfs" /bin/sh -c ':'
fi
for entry in "$FIXTURE"/{run,payload,dev}/v56-exitrd-stage.*; do
    if [[ -e $entry || -L $entry ]]; then
        printf 'Unexpected staging directory: %s\n' "$entry" >&2
        exit 1
    fi
done
printf 'ISOLATED_HOOK_OK:%s:%s\n' "$PROPAGATION" "$CORRUPT"
'''
            env = {**os.environ, "PATH": SYSTEM_PATH, "FIXTURE": str(root), "PROPAGATION": propagation,
                   "CORRUPT": "1" if corrupt else "0", "FAULT": fault, "LEFTOVER_PARENT": leftover_parent,
                   "SHARED_READONLY": str(int(shared_readonly)), "INTERRUPT_EXTRACTION": str(int(interrupt_extraction)),
                   "PUBLISHED_FAULT": published_fault, "STOCK_MARKER": str(int(stock_marker)),
                   "REAL_CPIO": self.tools["cpio"],
                   "OUTER_MOUNT_NS": os.readlink("/proc/self/ns/mnt"),
                   "OUTER_USER_NS": os.readlink("/proc/self/ns/user")}
            result = run_hook_fixture(
                [self.tools["unshare"], "--user", "--map-root-user", "--mount", "--propagation", "private", "/bin/bash", "-s"],
                env=env, script=script, timeout=20,
            )
            if fault:
                self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertNotIn("ISOLATED_HOOK_OK:", result.stdout)
                message = {"unexpected_mount": "Unexpected mounted shutdown environment",
                           "leftover_stage": "Unexpected staging directory"}[fault]
                self.assertIn(message, result.stderr)
            else:
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"ISOLATED_HOOK_OK:{propagation}:{int(corrupt)}", result.stdout)
            self.assertEqual(os.readlink("/proc/self/ns/mnt"), env["OUTER_MOUNT_NS"])
            self.assertEqual(list((root / "run").iterdir()), [], "Namespace mount leaked into the parent")
            if corrupt or interrupt_extraction or published_fault: self.assertIn("NOT READY", result.stderr)
            else: self.assertNotIn("NOT READY", result.stderr)
            if published_fault == "readonly_busy_commit":
                self.assertIn("could not enable the verified shutdown environment", result.stderr)
            if published_fault in ("log_probe_foreign", "log_probe_persistent"):
                self.assertIn("could not restore the retained boot log", result.stderr)
            if published_fault in ("log_probe_once", "busy_root"):
                self.assertIn("original boot log restored", result.stderr)

    def test_real_mount_topology_under_shared_run_preserves_log_and_parent_propagation(self):
        self.run_namespace("shared")

    def test_real_mount_topology_under_private_run_preserves_log_and_cleans_staging(self):
        self.run_namespace("private")

    def test_real_integrity_failure_under_shared_run_never_publishes(self):
        self.run_namespace("shared", corrupt=True)

    def test_shared_run_and_dev_readonly_payload_publish_to_dracut(self):
        self.run_namespace("shared", shared_readonly=True)

    def test_real_busy_rejected_root_recovers_the_original_boot_log_bind(self):
        for propagation, isolated in (("private", False), ("shared", True)):
            with self.subTest(propagation=propagation):
                self.run_namespace(propagation, shared_readonly=isolated, published_fault="busy_root")

    def test_readonly_and_busy_rejected_mount_has_no_shutdown_entry_or_ready_record(self):
        for fault in ("readonly_busy", "readonly_busy_commit"):
            with self.subTest(fault=fault):
                self.run_namespace("private", published_fault=fault)

    def test_failed_probe_after_log_unbind_restores_only_a_confirmed_log_target(self):
        for fault in ("log_probe_once", "log_probe_persistent", "log_probe_foreign"):
            if fault == "log_probe_foreign" and not shutil.which("nsenter", path=SYSTEM_PATH):
                continue
            with self.subTest(fault=fault):
                self.run_namespace("shared", shared_readonly=True, published_fault=fault)

    def test_real_rejected_receipt_restores_stock_tree_in_dracut_and_shared_peer(self):
        for propagation, isolated in (("private", False), ("shared", True)):
            with self.subTest(propagation=propagation):
                self.run_namespace(propagation, shared_readonly=isolated, published_fault="wrong_receipt")

    @unittest.skipUnless(shutil.which("nsenter", path=SYSTEM_PATH), "nsenter unavailable")
    def test_published_noexec_root_in_caller_is_rejected_with_matching_receipt(self):
        self.run_namespace("shared", shared_readonly=True, published_fault="caller_noexec")

    @unittest.skipUnless(shutil.which("nsenter", path=SYSTEM_PATH), "nsenter unavailable")
    def test_real_dracut_only_overmount_survives_and_covered_payload_is_disarmed(self):
        for overlay in ("foreign_root", "foreign_log"):
            for marker in (True, False):
                with self.subTest(overlay=overlay, marker=marker):
                    self.run_namespace("shared", shared_readonly=True, published_fault=overlay, stock_marker=marker)

    @unittest.skipUnless(shutil.which("nsenter", path=SYSTEM_PATH), "nsenter unavailable")
    def test_usr_overmount_with_matching_receipt_rejects_the_published_payload(self):
        for propagation, isolated in (("private", False), ("shared", True)):
            with self.subTest(propagation=propagation):
                self.run_namespace(propagation, shared_readonly=isolated, published_fault="foreign_usr")

    def test_interrupted_extraction_with_shared_run_and_dev_cleans_up(self):
        self.run_namespace("shared", shared_readonly=True, interrupt_extraction=True)

    def test_namespace_rejects_mounted_environment_after_integrity_failure(self):
        self.run_namespace("shared", corrupt=True, fault="unexpected_mount")

    def test_namespace_rejects_leftover_staging_directory(self):
        for parent in ("run", "payload", "dev"):
            with self.subTest(parent=parent):
                self.run_namespace("private", fault="leftover_stage", leftover_parent=parent)


if __name__ == "__main__":
    unittest.main()
