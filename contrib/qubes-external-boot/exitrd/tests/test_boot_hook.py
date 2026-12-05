"""Boot-hook fault injection and isolated Linux mount checks.

Mock tests rewrite all machine paths into a TemporaryDirectory. Their mount,
archive and chroot programs are fakes, so they prove control flow only.

Namespace tests run mount/cpio/chroot with a synthetic payload containing only
the local shell and its libraries. Their transient hook copy omits ONLY tmpfs
noswap and its checks: Linux forbids noswap in unprivileged user namespaces.
The production hook is unchanged. These tests establish mount topology, not
noswap. They first create a separate user AND mount namespace, then make that
namespace private. No host mounts, devices, real initramfs, volumes or shutdown
programs are touched. They do not establish V56 boot/shutdown or memory erasure.
"""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


HOOK = Path(__file__).resolve().parents[1] / "stage-exitrd.sh"
SYSTEM_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"


def rewritten_hook(root, mock=False, unprivileged=False):
    source = HOOK.read_text()
    for old, new in (
        ("/usr/lib/v56-exitrd", str(root / "payload")),
        ("/sys/fs/selinux", str(root / "sys/fs/selinux")),
        ("/proc/cmdline", str(root / "proc/cmdline")),
        ("/dev/kmsg", str(root / "dev/kmsg")),
        ("/run", str(root / "run")),
    ):
        source = source.replace(old, new)
    if mock:
        source = source.replace("PATH=/usr/sbin:/usr/bin:/sbin:/bin", f"PATH={root}/mockbin:/usr/bin:/bin")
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
    if path == str(run):
        data = dict(FSTYPE='ext4' if case == 'disk_run' else 'tmpfs', PROPAGATION=os.environ['RUN_PROPAGATION'])
    else:
        if case == ('holder_query_fails' if holder(path) else 'mount_query_fails'): die()
        data = state[path]
    print(' '.join(data[c] for c in cols))
elif name == 'mountpoint':
    sys.exit(0 if case == 'existing_mount' else 1)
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
        state[target] = dict(FSTYPE='tmpfs', OPTIONS=opts, PROPAGATION=propagation)
    elif '--make-rprivate' in args:
        assert holder(target), 'Global propagation changes are forbidden'
        if case == 'holder_private_fails': die()
        state[target]['PROPAGATION'] = 'shared' if case == 'holder_still_shared' else 'private'
    elif '--make-private' in args:
        assert Path(target).name == 'log', 'Only cloned boot log propagation may change'
        if case == 'log_private_fails': die()
        state[target]['PROPAGATION'] = 'shared' if case == 'log_still_shared' else 'private'
    elif '--bind' in args:
        if case == 'bind_fails': die()
        shutil.copytree(args[-2], target, dirs_exist_ok=True)
        state[target] = dict(FSTYPE='tmpfs', OPTIONS='rw', PROPAGATION=os.environ['RUN_PROPAGATION'])
    elif '--move' in args:
        if case == 'move_fails': die()
        src, dst = map(Path, args[-2:])
        assert state[str(src.parent)]['PROPAGATION'] == 'private'
        assert state[str(src)]['PROPAGATION'] == 'private'
        for key in state:
            if key.startswith(str(src) + '/'):
                assert state[key]['PROPAGATION'] == 'private'
        dst.rename(root / 'covered-original')
        src.rename(dst)
        src.mkdir()
        for key in list(state):
            if key == str(src) or key.startswith(str(src) + '/'):
                state[str(dst) + key[len(str(src)):]] = state.pop(key)
        if case == 'signal_during_move': os.kill(os.getppid(), signal.SIGHUP)
    else:
        raise AssertionError(args)
    save()
elif name == 'umount':
    target = args[-1]
    if case == 'umount_fails': die()
    if holder(target) and case == 'holder_cleanup_fails': die()
    if any(key.startswith(target + '/') for key in state): die()
    assert target in state
    del state[target]
    save()
    path = Path(target)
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
    if case == 'ready_copy_fails': die()
    shutil.copyfile(args[-2], args[-1])
else:
    raise AssertionError(name)
'''


class BootHookTests(unittest.TestCase):
    def run_hook(self, case="success", cmdline="quiet root=UUID=FICTITIOUS", propagation="shared"):
        temporary = tempfile.TemporaryDirectory(prefix="v56-hook-inert-")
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
        if case == "no_existing_log": shutil.rmtree(root / "run/initramfs/log")
        mock = root / "mockbin/mock"
        mock.write_text(MOCK)
        mock.chmod(0o700)
        for name in ("findmnt", "mountpoint", "sha256sum", "mount", "umount", "cpio", "chroot", "cp"):
            (root / "mockbin" / name).symlink_to("mock")
        copy = rewritten_hook(root, mock=True)
        result = subprocess.run(
            ["/bin/bash", "-c", 'set -eu; umask 022; trap \'printf "CALLER_TRAP\\n"\' EXIT; . "$1"; printf "CALLER_CONTINUED:%s:%s\\n" "$-" "$(umask)"', "inert-hook-test", str(copy)],
            env={**os.environ, "CASE": case, "FIXTURE": str(root), "RUN_PROPAGATION": propagation},
            capture_output=True, text=True, timeout=15,
        )
        calls_path = root / "calls.jsonl"
        calls = [json.loads(line) for line in calls_path.read_text().splitlines()] if calls_path.exists() else []
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("CALLER_CONTINUED:", result.stdout)
        self.assertIn(":0022", result.stdout)
        self.assertTrue(result.stdout.endswith("CALLER_TRAP\n"), result.stdout)
        return root, result, calls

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
                self.assertFalse(list((root / "run").glob("v56-exitrd-stage.*")))
                propagation_calls = [c for c in calls if c[0] == "mount" and c[1].startswith("--make-")]
                self.assertEqual([c[1] for c in propagation_calls], ["--make-rprivate", "--make-private"])
                self.assertFalse(any(c[-1] in (str(root / "run"), str(root / "run/initramfs/log"), "/") for c in propagation_calls))
                state = json.loads((root / "mounts.json").read_text())
                self.assertEqual(set(state), {str(published), str(published / "log")})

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
                    self.assertFalse(list((root / "run").glob("v56-exitrd-stage.*")))

    def test_debug_overrides_and_quoted_names_are_rejected_before_mount(self):
        for token in (
            "rd.break", "rd.break=shutdown", "rdbreak", "rdbreak=shutdown", "rd.shell=1", "rd.shell",
            "rdshell", "rdshell=1", "rd.emergency=halt", "rd.emergency", '"rd.break=shutdown"', '"rd.shell"=1', "'rd.shell=1'",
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

    def test_no_existing_log_needs_no_bind(self):
        root, result, calls = self.run_hook("no_existing_log")
        self.assertEqual(result.stderr, "")
        self.assertFalse(any(call[:2] == ["mount", "--bind"] for call in calls))
        self.assertTrue((root / "run/initramfs/etc/v56-exitrd/READY").is_file())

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
        for program in ("unshare", "mount", "umount", "findmnt", "mountpoint", "chroot", "cpio", "ldd"):
            if not shutil.which(program, path=SYSTEM_PATH): raise unittest.SkipTest(f"{program} unavailable")
        probe = subprocess.run(
            ["unshare", "--user", "--map-root-user", "--mount", "--propagation", "private", "/bin/true"],
            capture_output=True, text=True, timeout=10,
        )
        if probe.returncode:
            raise unittest.SkipTest("isolated user/mount namespace unavailable: " + probe.stderr.strip())

    def make_payload(self, root, corrupt=False):
        source = root / "synthetic-source"
        for directory in ("bin", "usr/sbin", "etc/v56-exitrd", "etc/cmdline.d", "log"):
            (source / directory).mkdir(parents=True)
        shutil.copyfile(Path("/bin/sh").resolve(), source / "bin/sh")
        (source / "bin/sh").chmod(0o755)
        libraries = subprocess.run(["ldd", "/bin/sh"], capture_output=True, text=True, check=True, timeout=10).stdout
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
            ["cpio", "--create", "--format=newc", "--owner=0:0", "--null", "--quiet"], cwd=source,
            input=("\0".join(names) + "\0").encode(), capture_output=True, check=True, timeout=10,
        ).stdout
        (root / "payload/payload.cpio").write_bytes(archive)
        (root / "payload/payload.sha256").write_text(hashlib.sha256(archive).hexdigest() + "  payload.cpio\n")

    def run_namespace(self, propagation, corrupt=False):
        with tempfile.TemporaryDirectory(prefix="v56-hook-namespace-") as temporary:
            root = Path(temporary)
            for directory in ("run", "proc", "sys/fs/selinux", "dev", "payload"):
                (root / directory).mkdir(parents=True)
            (root / "proc/cmdline").write_text("quiet root=UUID=FICTITIOUS\n")
            self.make_payload(root, corrupt)
            rewritten_hook(root, unprivileged=True)
            script = r'''
set -eu
# Do not proceed to ANY mount unless isolation is established first.
[[ $(readlink /proc/self/ns/mnt) != "$OUTER_MOUNT_NS" ]]
[[ $(readlink /proc/self/ns/user) != "$OUTER_USER_NS" ]]
[[ $(findmnt -nro PROPAGATION -T /) == private ]]
mount -t tmpfs -o size=32M,nodev,nosuid tmpfs "$FIXTURE/run"
if [[ $PROPAGATION == shared ]]; then mount --make-shared "$FIXTURE/run"; fi
[[ $(findmnt -nro PROPAGATION -M "$FIXTURE/run") == "$PROPAGATION" ]]
mkdir -p "$FIXTURE/run/initramfs/log"
printf 'original boot log\n' > "$FIXTURE/run/initramfs/log/boot.log"
touch "$FIXTURE/run/initramfs/.need_shutdown"
log_inode=$(stat -Lc '%d:%i' "$FIXTURE/run/initramfs/log")
umask 022
. "$FIXTURE/hook.sh"
[[ $(umask) == 0022 ]]
[[ $(findmnt -nro PROPAGATION -M "$FIXTURE/run") == "$PROPAGATION" ]]
[[ $(stat -Lc '%d:%i' "$FIXTURE/run/initramfs/log") == "$log_inode" ]]
[[ $(cat "$FIXTURE/run/initramfs/log/boot.log") == 'original boot log' ]]
if [[ $CORRUPT == 1 ]]; then
    ! mountpoint -q "$FIXTURE/run/initramfs"
    [[ -f $FIXTURE/run/initramfs/.need_shutdown ]]
    [[ ! -e $FIXTURE/run/initramfs/bin/sh ]]
    [[ ! -e $FIXTURE/run/initramfs/shutdown ]]
else
    mountpoint -q "$FIXTURE/run/initramfs"
    mountpoint -q "$FIXTURE/run/initramfs/log"
    read -r fs opts < <(findmnt -nro FSTYPE,OPTIONS -M "$FIXTURE/run/initramfs")
    [[ $fs == tmpfs && ,$opts, != *,noexec,* ]]
    [[ -f $FIXTURE/run/initramfs/etc/v56-exitrd/READY ]]
    [[ ! -e $FIXTURE/run/initramfs/.need_shutdown ]]
    chroot "$FIXTURE/run/initramfs" /bin/sh -c ':'
fi
! compgen -G "$FIXTURE/run/v56-exitrd-stage.*"
printf 'ISOLATED_HOOK_OK:%s:%s\n' "$PROPAGATION" "$CORRUPT"
'''
            env = {**os.environ, "PATH": SYSTEM_PATH, "FIXTURE": str(root), "PROPAGATION": propagation,
                   "CORRUPT": "1" if corrupt else "0", "OUTER_MOUNT_NS": os.readlink("/proc/self/ns/mnt"),
                   "OUTER_USER_NS": os.readlink("/proc/self/ns/user")}
            result = subprocess.run(
                ["unshare", "--user", "--map-root-user", "--mount", "--propagation", "private", "/bin/bash", "-s"],
                env=env, input=script, capture_output=True, text=True, timeout=20,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn(f"ISOLATED_HOOK_OK:{propagation}:{int(corrupt)}", result.stdout)
            self.assertEqual(os.readlink("/proc/self/ns/mnt"), env["OUTER_MOUNT_NS"])
            self.assertEqual(list((root / "run").iterdir()), [], "Namespace mount leaked into the parent")
            if corrupt: self.assertIn("NOT READY", result.stderr)
            else: self.assertNotIn("NOT READY", result.stderr)

    def test_real_mount_topology_under_shared_run_preserves_log_and_parent_propagation(self):
        self.run_namespace("shared")

    def test_real_mount_topology_under_private_run_preserves_log_and_cleans_staging(self):
        self.run_namespace("private")

    def test_real_integrity_failure_under_shared_run_never_publishes(self):
        self.run_namespace("shared", corrupt=True)


if __name__ == "__main__":
    unittest.main()
