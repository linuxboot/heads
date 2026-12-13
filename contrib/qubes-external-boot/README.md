# External boot maintenance and exitrd corrections (R6)

This package revises the sources published in Heads PR #2275. It includes the
previous wiki fixes for maintenance locking and activation-copy hash checks,
and the subsequent review fixes for exitrd validation, process cleanup, retry
logs, dracut configuration and tests.

The previously published R6 maintenance and exitrd code was installed and tested
on the V560TU with Qubes kernel 6.18.64-1.qubes.fc41.x86_64. The candidate passed the separate
exitrd verification before activation. The subsequent boot completed with DUK
unsealing and an exitrd READY marker matching the verified payload. The shutdown
recording shows the return to initrd, unmount of /oldroot and the device-mapper
teardown stage before poweroff. These tests used the existing Dasharo Heads
0.9.1 firmware; the proposed Heads USB-storage firmware patch still needs its
own hardware boot and TPM-unseal test.

The follow-up corrections accept complete trial-produced profiles, tolerate
non-UTF-8 task names and keep interrupted source staging outside the component
directories. Publication uses Linux `renameat2(RENAME_NOREPLACE)`; staging and
destination must share the same mount. Further changes cover header-copy locking,
failed activation and payload cleanup, provider verification and backup durability.
Local tests cover migration and abrupt process termination. The upgrade from
the published R6 was also tested on the same V560TU with Dasharo Heads 0.9.1.
Qubes booted with the updated image, the exitrd `READY` hash matched the
verified payload, and the laptop powered off cleanly from that session.
The historical R6 inventory remains available for migration and rollback.

In `query()`, cleanup retains the process handle if a handled signal arrives
during startup. Repeated handled interrupts are deferred during bounded cleanup,
and the process-group leader is not reaped until the final group signal has been
sent. The controller runs the candidate verifier in supervised mode: its readers
share the verifier's exclusive process group, so forced termination also reaches
them if the verifier cannot handle a signal. Direct use of the verifier retains
its separate reader groups. The header check and the supervised payload check
both inherit the maintenance lock. Their readers keep it while using the RAM
workspace, even if the controller exits first. The standalone verifier also checks active
swap before reading the image or starting its readers. Keep disk-backed swap
and zram writeback disabled throughout verification.

Before activation, the verifier checks the outer initramfs in archive order.
The five public exitrd files, the detached header and `etc/crypttab` must each
have one regular entry. For the public files it also compares the bytes with
those returned by `lsinitrd`. This check runs before Heads adds the DUK at boot.
It accepts complete newc or crc archives with trailers, including a main
archive after dracut's early newc archive. For a raw crc main archive, the
header and payload checks account for the way `lsinitrd` in dracut 103
selects its reader. GNU cpio's zero checksum for a symbolic link is accepted;
the checksums on regular files are still verified.

Supported compression is gzip, bzip2, xz, LZMA with the usual `5d 00`
header, zstd (via `libzstd.so.1`), and the legacy LZ4 format emitted by
`dracut --lz4` (`lz4 -l`, with `liblz4.so.1` for the verifier).
Heads pads the image to a 512-byte boundary before appending the DUK archive
in RAM. A final legacy LZ4 stream needs at least four zero bytes before that
archive. If the existing padding and Heads' padding together fall short,
verification stops with `Insufficient LZ4 padding for the Heads overlay`.
Rebuild the candidate with another supported compressor such as gzip and
verify it again. Modern LZ4 frames and LZO also stop before a receipt.

Validation assumes trusted dom0 build tools and sources. It checks payload
structure, dependencies, selected source bytes and excluded paths. For ELF
dependencies it checks the supported embedded RPATH/RUNPATH entries and
`/usr/lib64`, `/lib64`, `/usr/lib` and `/lib`. If a library can be found
only through the payload's `ld.so.cache`, validation stops before activation.
Each required
shutdown command must resolve to the bytes of its expected dom0 executable.
This includes `ls` to identify processes holding `/oldroot` and `rm` to remove
completed shutdown hooks. The check accepts dracut's `sh` link to the installed Bash
and checks the shutdown script against the source from dracut. Validation does not authenticate arbitrary root-supplied
payload code or prove that renamed data contains no secret.

## Local update and recovery

`v56-maint-r6.py` is the standalone local updater. Its `check` action reads the
installed code, the maintenance CLI executable bits and the system identity.
For a migration it also checks the staging layout, mount write flags and access
to the directories where it would replace files. Before updating or restoring
code, it checks the immutable and append-only flags on each replacement target
and the directories used for the rename. If it cannot read the flags or finds
either flag set, it stops and identifies the path. Each file to be replaced must
share its parent directory's mount. If an earlier journal prevents a new
update, both `check` and `apply` identify the journal to roll back. Keep the
layout writable throughout the update or rollback. Its `apply` action
backs up the existing code and replaces only recognized maintenance/exitrd
components. `rollback BACKUP` restores the saved code and permissions after
checking every affected file. The backup contains code and installation UUIDs,
not the LUKS header, DUK, ROM or initramfs.

During migration or rollback, the updater uses a private directory on the
source filesystem to exchange the new file with the old one atomically. It
checks the displaced file before discarding it. A Linux read lease prevents
discarding a file still open for writing. Before changing source files, the
updater tests both the exchange and the lease on the staging filesystems.
If an editor saves during replacement, the
updater can leave the new file at the live path and the displaced edit at
the reported private path. Once the other writer has finished, move that
retained file out of the private staging directory to a safe location. Save
any separate edits at the live path, reconcile the live file with a recognized
version, then retry with this updater and the recorded backup. An older updater
cannot reconcile an interrupted exchange.

If an update fails, its automatic rollback tracks which files that run actually
replaced. If another writer installs a copy of the proposed code, rollback can
stop and report the conflict even when the bytes match. A later manual rollback
uses the versions recorded in the journal. Save any live changes you want to
keep before retrying.

The printed recovery command uses the absolute path of the running updater and
the backup directory, with shell quoting for both paths.

Before replacing an earlier standalone updater, preserve an unmodified copy of
that exact file under a separate name and run its `check` command. If it reports
an interrupted migration, keep its recorded backup path and finish recovery
before starting another build. The current updater can recover the published R6
journals. Use it for an interrupted `prepared` journal when later owner changes
prevent the older updater from restoring it. Keep the saved executable for
layouts that require its original staging behavior, described below.

The updater recognizes the complete published R6 inventory separately from the
`reviewed-r6-hardened` profile. For an installation from commit `8fffd249`,
`check` reports `published-r36` for the installed R36 maintenance tools and exitrd when both match.
For commits `02238d8` and `f8f745e`, it reports `published-f8f745e` for both
the maintenance tools and the exitrd. Both commits installed the same nine
files. Updating from either changes the maintenance CLI, its dracut module
and the exitrd payload builder.

If `check` reports `reviewed-r6-hardened` for the maintenance tools and
`published-f8f745e` for the exitrd, only the payload builder differs.
To replace it, `/usr/local/lib/v56-exitrd` and `/usr/local/lib` must share a
writable mount. After the update, `check` reports `fixed` for the exitrd and
`current` for the installation. The existing boot images stay unchanged.

Keep the existing backups during the upgrade. Use the newest updater to roll
back the migrations in reverse order. Pending migrations must be recovered
first. A record still in `prepared`
state never authorized source writes: rollback durably cancels it and reports
`CODE_UPDATE_CANCELLED` (or `CODE_ALREADY_CANCELLED` on retry), preserving any
later source or configuration changes. This is cancellation, not source restoration.

This revision stages component replacements outside the component directories.
An unchanged fixed library on a separate mount can be retained during an update
and its rollback. A legacy backup that requires changing files inside a component
directory mounted separately from its parent cannot use this staging layout.
Rollback stops before changing sources or the backup record and prints the two
directories. Run `findmnt -T PATH -o ID,TARGET,SOURCE,OPTIONS` on each. A bind
mount can have the same source but a different mount ID. Restore the layout in
which both paths share a writable mount and the expected component files remain
visible at their original paths. For example, remove a redundant bind mount if
you have confirmed the files underneath are the same. If the mount holds the
only copy of those files, keep it intact until you can restore that layout with
the files and permissions preserved. Then repeat the printed rollback command.
An original updater that staged inside each target directory may recover its own
legacy backup.
The later published R6 updater also uses external staging, so saving that version
does not make it compatible with a separately mounted component directory.
Use a saved updater only when it supports both the backup and the current layout.

Before using a saved updater, account for completed newer journals: the published
R6 updater validates every journal before excluding completed records and rejects
the newer delivery's hashes. Prefer the newest updater for recovery. If a compatible
saved updater is necessary, first finish the newer rollback with the newest updater,
then explicitly archive each completed newer journal using its recorded path:

```sh
sudo python3 -I ~/v56-maint-r6.py archive /var/lib/v56-maint-r6/NEWER-BACKUP
```

`archive` validates the complete journal, confirms the root filesystem UUID,
and accepts only `rolled-back` or `cancelled` records. It refuses to proceed
while a migration is active. You can archive a completed journal after switching
to another profile or changing automatic inclusion. Archiving only moves the
journal. A later rollback still checks the current files, permissions and
automatic inclusion against the selected backup before restoring code.
On the same mount, `archive` atomically moves the whole private journal directory
into `/var/lib/v56-maint-r6-archive/` and syncs both parent directories. If the
rename crosses mounts or the backup directory is itself a mount point and the
rename returns EBUSY, it retains the directory at the original path and atomically
renames `manifest.json` to `.v56-r6-archived-manifest` inside it.
The two published R6 updaters ignore a directory containing only private staging
names. This keeps the original manifest inode, permissions and contents intact
and leaves the older updater free to recover its own backup. Existing archives
are preserved. `CODE_BACKUP_ARCHIVED` gives the retention path after the rename
is synced. Repeat `archive` with the original backup path after interrupted
output to confirm completion with `CODE_BACKUP_ALREADY_ARCHIVED`.
Keep both the archive and the original updater. Do not remove or edit journals to
bypass validation. Once the incompatible newer journals have been archived, use
the actual compatible saved executable and historical backup paths:

```sh
sudo python3 -I /path/to/saved-older-v56-maint-r6.py rollback /var/lib/v56-maint-r6/RECORDED-BACKUP
```

For a rollback that restored files, expect `CODE_ROLLBACK_VERIFIED` or
`CODE_ALREADY_ROLLED_BACK` on retry. For cancellation of a `prepared` journal,
expect `CODE_UPDATE_CANCELLED` or `CODE_ALREADY_CANCELLED`. Either completes its
respective recovery. Before running a saved updater that cannot read the terminal
journal, complete the archive step above.

The updater preserves the four UUID assignments and the existing automatic
exitrd configuration. It temporarily blocks the maintenance CLI first and both
dracut module entrypoints while files are replaced, then publishes the complete
corrected module entrypoints and restores the CLI last.
A failed operation can be recovered from the durable backup with a compatible updater. An interrupted
update must be recovered before another build. Recovery preserves any retained
maintenance RAM workspace; it requires the related processes to be idle. Normal kernel updates, direct
dracut invocations and older maintenance commands must remain idle.

Installing code does not rebuild the boot image or replace the exitrd already
retained in RAM. A candidate build, verification, backed-up activation and a
physical boot/shutdown test are subsequent steps.

## Exitrd trial installer compatibility

The separate `exitrd-r6.py` retains the R5 trial interface. It recognizes complete
`original-v56`, `reviewed-public`, `reviewed-r6`, `published-r36`,
`published-f8f745e` and `reviewed-r6-hardened` maintenance profiles and rejects
mixed versions. UUID assignments are parsed as literal values, never
executed, and the root UUID must match the running system.

The trial installer adds or verifies the five exitrd components. It does not
upgrade differing installed files; use the local updater for that operation.
`datashur/` contains the current sources with UUID placeholders. Historical
profile hashes remain available so an existing installation can be recognized.

The reviewed package versions remain dracut 103-4.fc41, systemd
256.17-1.fc41 and util-linux 2.40.4-1.fc41. SELinux support is unchanged. This is
a targeted implementation for review, not a distribution-independent installer.

The datashur dracut module requires a full initramfs build. It refuses
`--kernel-only`, which would omit the detached header and its crypttab entry,
and `--no-kernel`, which skips the drivers that may be needed to open the root volume.
The separate shutdown payload uses `--no-kernel` and does not include the datashur module.
Heads loads a standalone initramfs. Both candidate commands select that
format with `--no-uefi`, and the module rejects direct builds in UEFI mode.
Both candidate commands check that `/run/datashur-maint/tmp` is a private,
root-owned directory on the prepared RAM mount before starting dracut.
Keep that mount in place until the build finishes.
Direct dracut builds retain an open reference to the verified BOOT directory
through the final write. After acquiring the maintenance lock, a direct build
requires `--force` to replace an existing BOOT image or the named candidate
in maintenance RAM. `datashur-maint candidate` supplies this flag. Before
rebuilding, it checks that an existing RAM candidate belongs to root, has a
single link and grants no permissions to group or others. If it refuses the
file, it leaves the previous candidate and its checksum receipt in place.
The installed dracut configuration preserves an explicit output name before
dracut resolves links. A BOOT image symlink is rejected even when it points
at a valid candidate in RAM. An explicit build to that RAM path still works.
If the output was chosen implicitly and could refer to the BOOT link, the
build stops before copying the image.
BOOT must be owned by root, with write access limited
to its owner. An existing image must also belong to root, grant no permissions
to group or others, and have a single link. A file mount is rejected. For a new
image, the guard checks whether inherited permissions would grant access to
other accounts. When `kernel-install` supplies the output directory on tmpfs,
use a private directory owned by root. An existing `initrd` there must also
be a private, root-owned regular file with one link.
If an existing BOOT image is too permissive, use the candidate and
activate workflow to replace it. Changing its mode alone leaves any previously
opened file descriptors usable. Keep the output filename, mounts and permissions
stable until dracut finishes copying the image. The guard rejects `--include`
destinations that could overwrite the generated `/etc/crypttab` or
`/luks/header.img`. When the exitrd module is included, it also protects the
shutdown archive, its checksum and metadata, and the pre-pivot hook. An overlay
targeting a protected file or one of its parent directories is refused.
Use the real destination directory for each include. Independent overlays can
install symbolic links as content. An overlay must not write through a link
supplied by another include or through a nested link in the destination
directory. With older maintenance libraries the trial uses a conservative check:
directory overlays containing links need independent destination trees, and
existing destination trees receiving a directory overlay must be link-free.
Keep the input directories stable throughout the build.
With the current maintenance module, a trial builds its candidate in a private
directory in RAM. After dracut and the header check succeed, the trial publishes
the image under the candidate name without replacing an earlier image. Older
maintenance modules accept only that final name. On those systems the trial
reserves it first and removes its own incomplete image after a failed build
has stopped. The controller waits up to five seconds for the leader and
checks that the process group is gone before releasing its workspace. If
termination cannot be confirmed, the trial reports the group, the log and
the private workspace in RAM. A worker awaiting collection can keep that
workspace in place. Killing the controller itself can prevent cleanup.
If cleanup fails after the candidate has been published, the trial prints the
`verify` command when the image is still available under its original name
with a single link. Use that command to continue from the image already in RAM.
If the full trial verification fails, the trial removes its own failed candidate
so the build can be retried. Running `verify` separately leaves the image in RAM.
If a report write failed, inspect the reported cause. A missing report or a
valid report for an earlier image of the same kernel can be created or
refreshed by running `verify` again. If an existing report is unreadable or
unrecognized, inspect the report at the path shown. To start over, preserve any
needed diagnostics before running `datashur-maint finish`, which releases the
RAM workspace for all kernels. Then prepare the header, rebuild the candidate
with the `v56-exitrd` module included, and verify it before activation.
A failure to retain additional diagnostics is reported separately from the result
of candidate verification.

A direct build keeps the temporary exitrd archives inside dracut's work tree.
Its normal exit cleanup removes them on interruption. An explicit `--keep`
or a signal that prevents exit cleanup can leave that tree in maintenance RAM.
Once the payload and boot hook are installed and temporary archives have been
removed, a failure to save the remaining diagnostic files produces a warning.
Dracut can still finish writing the image.

Pinning the directory prevents a remount from redirecting the write; it does not
make dracut's direct copy atomic. With `dracut --force` on an existing image, a
failed final copy can remove that image. Package scripts using the same direct
path share this limitation. To replace an existing boot image, retain a verified
backup and use the maintenance `candidate` and `activate` flow, including the separate
exitrd verification before activation. Before activating, inspect the dom0 kernel
command line in the intended Heads boot entry. If you will reuse the running
entry unchanged, `cat /proc/cmdline` shows its arguments. A single or double
quote anywhere, even in an unrelated argument, makes the boot hook skip exitrd
preparation. The hook also skips preparation if the boot entry contains
`rd.break`, `rdbreak`, `rd.shell`, `rdshell` or `rd.emergency`, with or
without a value. Even an unquoted `rd.shell=0` in the boot entry triggers
this check. Static image verification can still pass. After a physical boot,
check the exitrd `READY` marker and test shutdown separately.

`READY` records successful preparation at boot, but a remount with `noexec`
can leave it visible while preventing execution of `/run/initramfs/shutdown`.
Keep the mount flags and topology of `/run/initramfs` and its submounts
unchanged from the readiness check through execution of the shutdown script.

The boot hook prepares the shutdown files on a writable RAM mount that does
not propagate mounts to peers. It tries `/run`, the initramfs payload directory,
then `/dev`. When the only writable candidates are shared `/run` and
`/dev`, the worker uses a separate mount namespace. Its copy of `/dev`
holds the private staging mounts. Only the completed exitrd is published
through `/run/initramfs`. The worker compares a pending readiness record with
the expected payload checksum before moving the mount. It then checks the
root, log directory and record through dracut's view and confirms that the
published root permits execution. The only mounts expected there are the
shutdown root and, when retained, the boot log at `/run/initramfs/log`.
Once these checks pass, a single rename makes `shutdown`, `bin/sh` and
`etc/v56-exitrd/READY` available together. If a check or this rename fails,
those names remain unusable even on a read-only or busy mount. The worker
then attempts to restore the original directory. If its rollback checks see another mount
covering the payload or log, the worker leaves it in place and reports
`NOT READY`. The stock dracut restore marker remains in the original
directory. A successful rollback exposes it again. If the rejected tree stays
mounted, the hook keeps the stock restore disabled there so it cannot mix old
and new shutdown files. If rollback has already detached the boot log, the worker can
reattach it after confirming that both namespaces still show its original
exitrd mount with an uncovered log directory. If this check keeps failing,
the worker reports that it could not restore the log. Restoration assumes no
other process changes those mounts between the identity check and the unmount.

After preparing the header, run the following commands as root from the
directory containing `exitrd-r6.py`. Replace `KERNEL` with the kernel
version of the boot entry you are updating.

```sh
datashur-maint candidate KERNEL &&
    python3 -I ./exitrd-r6.py verify KERNEL &&
    datashur-maint activate KERNEL
```

The first command builds the image in RAM and requests the installed
`v56-exitrd` module for this build, even if automatic inclusion is disabled.
On an installation that only has the maintenance scripts, install the matching
exitrd components with `sudo python3 -I exitrd-r6.py install` first. The
persistent dracut settings for other builds are preserved. The second command checks the embedded
header and exitrd and records the image digest. If you rebuild the image,
repeat verification. Before creating a temporary file on USB, `activate`
checks that the image contains the `v56-exitrd` module and that both
receipts match this kernel and image digest. If the module is missing,
rebuild with it included. If the full verification receipt is missing,
run the verification command above.
`activate` checks its temporary USB copy against that digest before renaming
it over the destination. Use the maintenance `candidate` in the sequence above for activation.
The standalone trial builder is for inspection and creates no maintenance
activation receipt.
If the whole activation process group is terminated while `mktemp` is creating
the temporary file, before its name reaches the controller, an empty file may
remain. No image bytes have been copied at that point and the active image is
unchanged. The diagnostic reports this possibility; cleanup does not guess names
or remove other attempts' files.

## Separate trial commands on the intended dom0

After reviewing the source, the inspection command is:

```sh
sudo python3 -I exitrd-r6.py check
```

It reports the recognized prerequisite profile and exitrd state without creating
locks or changing files. The installation command is:

```sh
sudo python3 -I exitrd-r6.py install
```

Installation preserves existing identical components and refuses to overwrite
different files. If automatic inclusion is already enabled, only a complete,
identical installation is accepted and no components are rewritten. With no
automatic inclusion configuration present, the original staged-installation
behavior is retained. The trial installer does not create the automatic inclusion configuration.

An interrupted operation may leave an inert staging file in the parent directory,
outside the exact component inventory. No wildcard cleanup is performed. This
prevents new staging leftovers from blocking retry; it does not automatically
remove files left inside component directories by older interrupted installers.

Mutating operations acquire both the maintenance lock and the earlier exitrd
installer lock. Direct builds and the maintenance CLI use the same maintenance
lock, `/run/datashur-maint.lock`. It must be a root-owned regular file with one
link and mode `0600`. If an old lock has mode `0644`, stop maintenance, reboot
and repeat `prepare` on the fresh `/run` before building. Keep the existing lock
in place during the session so historical tools coordinate on the same inode.
The updated CLI and installers mark only a lock they created exclusively with
mode `0600`. The older tools leave its contents alone. An unmarked `0600` lock
may still have an open description predating a permission change. While holding
the flock, updated callers briefly obtain and release a Linux write lease on
that inode. Independent openers must close first; duplicates inherited by a
build can share the lock. On systems with write leases disabled, run the updated
CLI or installer first after reboot. For a standalone trial with an older CLI,
run the updated `exitrd-r6.py install` before `prepare` on those systems. Do not
chmod, replace or write marker text into an existing lock.
Run the installer while normal kernel updates and direct dracut
commands are idle: those programs and the old maintenance CLI do not share all
these locks.

The retained `candidate`, `verify` and `uninstall-staged` commands keep their
original trial scope. `candidate` builds in the existing maintenance RAM
workspace and requires automatic inclusion to be absent. `verify` checks the
header and the separate exitrd payload. Its receipt is not the maintenance CLI's
activation receipt. Verification reuses an identical report and can atomically
replace a recognized report for an earlier image of the same kernel after a
rebuild; foreign or inconsistent reports remain rejected.
`uninstall-staged` checks whether a trial directory or file is itself a mount
point (including a bind mount) before removing the first file. Restore a layout
with ordinary files and directories on writable mounts before retrying.
Removal is confirmed after the module and library parent directories are synced.
If a sync fails, repeat `uninstall-staged`; the retry syncs the parents even
when the component directories are already gone.

If `uninstall-staged` reports that the trial exitrd is active in RAM, keep the
running shutdown environment intact. Select a known-good pre-trial kernel and
its matching initramfs for the next boot. If the trial replaced the only copy
in that boot entry, first restore its verified pre-trial initramfs backup on
the external BOOT partition. The backup must work with your current unlock
credentials. Verify the restored boot files using your usual Heads signing and
verification procedure before making that entry the default. Keep the trial
components installed until the pre-trial entry has booted successfully.

After that boot, confirm the expected kernel with `uname -r` and check that
`/run/initramfs/etc/v56-exitrd/READY` is absent. Leave the marker in place if
it exists and check which initramfs the boot entry selected. Once running the
pre-trial image with automatic inclusion disabled, retry
`sudo python3 -I exitrd-r6.py uninstall-staged`. This removes the staged code;
the boot images already on BOOT are managed separately.

The exitrd build hook aborts a
build when its payload builder fails. The exitrd itself provides a shutdown
environment in RAM, not a full physical-memory wipe.

## Reproduce the delivery and tests

The Linux test suite requires GNU cpio (`cpio` on `PATH`) to create its test
archives. The migration tests exercise Linux file leases on temporary files.
If the default temporary filesystem does not support read leases, set `TMPDIR`
to a writable directory on a local filesystem that does. From this directory:

```sh
python3 make-delivery.py
python3 make-local-delivery.py
python3 -B -m unittest discover -s tests -p 'test_*.py'
python3 -B -m unittest discover -s exitrd/tests -p 'test_*.py'
```

Installer tests use synthetic files and mocked host checks. The exitrd tests use
inert archives and isolated mount namespaces; they do not run a shutdown. Test
results do not establish a fresh installation, boot or TPM unseal on hardware.
The generated delivery embeds the same five exitrd sources and profile data so
the installed component contents can be inspected before execution.
