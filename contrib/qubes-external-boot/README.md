# External boot maintenance and exitrd corrections (R6)

This package revises the sources published in Heads PR #2275. It includes the
previous wiki fixes for maintenance locking and activation-copy hash checks,
and the subsequent review fixes for exitrd validation, process cleanup, retry
logs, dracut configuration and tests.

The R6 maintenance and exitrd code has been installed and tested on the V560TU
with Qubes kernel 6.18.64-1.qubes.fc41.x86_64. The candidate passed the separate
exitrd verification before activation. The subsequent boot completed with DUK
unsealing and an exitrd READY marker matching the verified payload. The shutdown
recording shows the return to initrd, unmount of /oldroot and the device-mapper
teardown stage before poweroff. These tests used the existing Dasharo Heads
0.9.1 firmware; the proposed Heads USB-storage firmware patch still needs its
own hardware boot and TPM-unseal test.

The follow-up installer corrections accept the complete trial-produced profiles,
tolerate non-UTF-8 task names and keep interrupted source staging outside the
component directories. Publication uses Linux `renameat2(RENAME_NOREPLACE)`;
staging and destination must share the same mount. These installer changes have
synthetic migration and abrupt-process-termination tests. The four maintenance
files and five installed exitrd components remain byte-identical to the tested
R6 version, so this does not require rebuilding an image on an existing R6 host.

In `query()`, cleanup retains the process handle if a handled signal arrives
during startup. Repeated handled interrupts are deferred during bounded cleanup,
and the process-group leader is not reaped until the final group signal has been
sent. Validation assumes trusted dom0 build tools and sources. It checks payload
structure, dependencies, selected source
bytes and excluded paths; it does not authenticate arbitrary root-supplied
payload code or prove that renamed data contains no secret.

## Local update and recovery

`v56-maint-r6.py` is the standalone local updater. Its `check` action reads the
installed code and system identity without changing files. Its `apply` action
backs up the existing code and replaces only recognized maintenance/exitrd
components. `rollback BACKUP` restores the saved code and permissions after
checking every affected file. The backup contains code and installation UUIDs,
not the LUKS header, DUK, ROM or initramfs.

The printed recovery command assumes that `v56-maint-r6.py` is in the current
user's home directory. If it is stored elsewhere, use its actual path in that
command.

Before replacing an earlier standalone updater, preserve an unmodified copy of
that exact file under a separate name and run its `check` command. If it reports
an interrupted migration, use that same older updater and the recorded backup
path to finish `rollback` before replacing the updater or starting another build.
Keep the saved updater while its backup may still be needed.

This revision stages component replacements outside the component directories.
An unchanged fixed library on a separate mount can be retained during an update
and its rollback. A legacy backup that requires changing files inside a component
directory mounted separately from its parent cannot use this staging layout.
The new rollback stops before changing sources or the backup record and directs
recovery to the saved older updater, which staged inside each target directory.
For such a legacy backup, use the actual saved executable and recorded backup
paths in this command:

```sh
sudo python3 -I /path/to/saved-older-v56-maint-r6.py rollback /var/lib/v56-maint-r6/RECORDED-BACKUP
```

Before switching updater versions, confirm `CODE_ROLLBACK_VERIFIED`, or
`CODE_ALREADY_ROLLED_BACK` after rerunning the rollback command if its output was
lost. The latter confirms that the saved original bytes and permissions still
match. Do not remove gates or edit the manifest to bypass an interrupted migration.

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
`original-v56`, `reviewed-public` and `reviewed-r6` maintenance profiles and
rejects mixed versions. UUID assignments are parsed as literal values, never
executed, and the root UUID must match the running system.

The trial installer adds or verifies the five exitrd components. It does not
upgrade differing installed files; use the local updater for that operation.
`datashur/` contains the current sources with UUID placeholders. Historical
profile hashes remain available so an existing installation can be recognized.

The reviewed package versions remain dracut 103-4.fc41, systemd
256.17-1.fc41 and util-linux 2.40.4-1.fc41. SELinux support is unchanged. This is
a targeted implementation for review, not a distribution-independent installer.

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
installer lock. Run the installer while normal kernel updates and direct dracut
commands are idle: those programs and the old maintenance CLI do not share all
these locks.

The retained `candidate`, `verify` and `uninstall-staged` commands keep their
original trial scope. `candidate` builds in the existing maintenance RAM
workspace and requires automatic inclusion to be absent. `verify` checks the
header and the separate exitrd payload. Its receipt is not the maintenance CLI's
activation receipt. There is no firmware, USB activation, reboot or shutdown
command in this installer.

The normal maintenance CLI still checks the header and base modules; it does not
automatically call the separate exitrd candidate verifier. Connecting these
checks is a further integration step. The exitrd build hook already aborts a
build when its payload builder fails. The exitrd itself provides a shutdown
environment in RAM, not a full physical-memory wipe.

## Reproduce the delivery and tests

From this directory:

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
