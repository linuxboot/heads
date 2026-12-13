# USB storage for normal boot: host regression tests

From the repository root:

```sh
bash tests/usb-boot-test/usb-boot-test.sh
bash tests/usb-boot-test/config-parent-test.sh
```

Requires Linux with procfs mounted at `/proc`, Bash, util-linux `script`, GNU
`timeout` and standard host tools (`sed`, `awk`, `grep`, `diff`, `mktemp`).
The OEM tests read a live directory
descriptor's mount ID from `/proc/<pid>/fdinfo`.
No root privileges, firmware image, USB drive or TPM are needed.

The tests run production functions and scripts with initramfs paths redirected
to one private temporary directory. Mounts, discovery, dialogs, configuration
writes (except in the persistence test), module insertion and TPM commands
are replaced by recording stubs.
Cleanup removes only the directory created by this invocation.

The cases check:

* An unset or disabled option does not enable USB storage.
* Enabling the option loads controllers before storage and before discovery,
  device selection or the generic boot mount.
* The real `insmod.sh`, with dummy modules and simulated TPM/module commands,
  measures each module into PCR5 before loading it and does not repeat the
  measurements when it is already loaded. Both TPM1 and TPM2 presence paths
  are exercised; TPM2 uses a character-device sentinel which is never opened.
  The fixture clears any inherited `MODULE_PCR` before testing the default.
  A separate case sets PCR7 explicitly and checks every module measurement.
* A valid configured device is accepted immediately. If its filesystem lacks
  a boot tree, discovery scans other disks and checks newly enumerated USB
  partitions even when an unrelated USB disk is already visible. Both phases
  share eight one-second polls. If `fdisk` omits a visible USB partition, the
  USB list supplies it immediately, including after the configured path used
  all eight waits. A failed capacity check or read-only mount can recover on
  a later poll. A configured USB disk with zero reported capacity gets
  its remaining polls before an already bootable internal disk is used.
  Two names for the same node cause one probe per poll.
  A mounted filesystem without a boot tree is probed once. Tests cover arrival
  and mount readiness at the final poll and after it. Disabling the option
  skips the wait and retries.
* A missing target returns discovery failure without entering recovery or
  requesting TPM operations. A loader that calls `DIE` cannot terminate the
  discovery caller, and controller failure prevents storage initialization.
* A valid mounted boot tree is reused if optional USB setup fails. When
  setup succeeds, the usual module measurements still happen exactly once.
  For normal boot, a loader failure still permits the ordinary disk scan.
  Callers preparing to sign boot files retain the loader error.
* With no configured OEM boot target, a failed optional storage load skips
  boot configuration and signing. With a configured USB target, the real
  OEM fatal handler and TERM trap stop the reset if the loader fails.
* The early OEM shortcut checks the selected partition for trust metadata.
  A blank partition skips signing. If the mount changes, the reset cannot
  save or sign another disk. The fixtures change mounts before saving, at
  the writable remount and during signing. They also check filename rejection
  and BLS entries with and without an installed `/boot` prefix. A fatal
  signature verification error exercises the read-only cleanup of the pinned mount.
* Device selection stops before scanning when initialization fails.
* If optional USB initialization fails, the generic boot path warns and still
  tries to mount the configured `/boot` read-only. A mount failure enters recovery.
  With the storage module already loaded, it waits for the configured device.
  Disabling the option skips USB setup and proceeds directly to the mount.
* Cancelling the configuration prompt changes nothing. Enabling and disabling
  record the intended setting without loading or unloading drivers themselves.
* Both GUIs offer the removal pause when USB boot storage is enabled. For a
  Xen boot from USB, the handoff test runs `kexec-boot.sh` with a recording
  `kexec` and a test terminal. It checks the order of loading, TPM finalization,
  unmounting and starting Xen. The test queues Enter before loading and checks
  that the prompt waits for a fresh Enter. EOF or TERM at the prompt unloads
  the staged image. A failed unmount stops the handoff. Other cases cover an
  internal boot disk, disabled settings, a non-Xen entry, an initramfs path
  query and failures to identify the mount or load the image.
* The actual configuration setters and merge function preserve the setting in
  the temporary config files. Separate GUI processes read the previous toggle,
  updates replace rather than duplicate the setting, and unrelated values survive.
* A missing optional module returns without the mandatory loader's prompt.
  DUK setup and resealing refuse a failed module load or a previous failed
  attempt in the same session, including after a retry or a settings change.
* Sealing reads current PCR5 when this option is enabled, keeps the existing
  keyboard case, and otherwise retains the existing future-PCR5 branch.

`functions.sh`, `config-gui.sh` and `insmod.sh` retain their production control
flow. `generic-init.sh` and `kexec-seal-key.sh` cannot be sourced safely as whole
scripts: the test extracts the complete `mount_boot()` function, the startup
checks for DUK setup and resealing, and the PCR5 policy branch using unique
checked anchors. It never executes their boot or key-slot
management bodies. This tests policy selection, not successful TPM sealing.

These tests do not prove USB enumeration timing, a physical TPM unseal, or a
successful boot on a laptop. Configuration persistence is checked in files,
not by saving a ROM or rebooting firmware. They also do not replace testing the complete
signature/hash verification and recovery paths.

The parent-GUI regression runs the real configuration menu in a child process
of each GUI (normal and Basic). It checks that both reload the saved option
even when the child changes it and then exits with an error. It also checks the device used
on a subsequent remount. Leaving the menu without a successful selection keeps
the discovered device, including when the saved path uses single quotes.
Selecting a device and then failing to mount another in the same menu keeps
the last successful selection from either the Options menu or the mount error
prompt. Dialogs, mounts and USB loaders are simulated.

To check the same suite against another source tree, set `HEADS_SOURCE_ROOT`
to that tree's absolute path. A tree without this feature is expected to fail.
