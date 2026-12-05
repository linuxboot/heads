# USB storage for normal boot: host regression tests

From the repository root:

```sh
bash tests/usb-boot-test/usb-boot-test.sh
bash tests/usb-boot-test/config-parent-test.sh
```

Requires Bash and standard host tools (`sed`, `awk`, `grep`, `diff`, `mktemp`).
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
* A missing target returns discovery failure without entering recovery or
  requesting TPM operations. A loader that calls `DIE` cannot terminate the
  discovery caller, and controller failure prevents storage initialization.
* Device selection stops before scanning when initialization fails.
* The generic boot path retains its recovery behavior on mount failure and
  reaches recovery without attempting a mount when USB initialization fails.
* Cancelling the configuration prompt changes nothing. Enabling and disabling
  record the intended setting without loading or unloading drivers themselves.
* The actual configuration setters and merge function preserve the setting in
  the temporary config files. Separate GUI processes read the previous toggle,
  updates replace rather than duplicate the setting, and unrelated values survive.
* Sealing reads current PCR5 when this option is enabled, keeps the existing
  keyboard case, and otherwise retains the existing future-PCR5 branch.

`functions.sh`, `config-gui.sh` and `insmod.sh` retain their production control
flow. `generic-init.sh` and `kexec-seal-key.sh` cannot be sourced safely as whole
scripts: the test extracts the complete `mount_boot()` function and PCR5 policy
branch using unique checked anchors. It never executes their boot or key-slot
management bodies. This tests policy selection, not successful TPM sealing.

These tests do not prove USB enumeration timing, a physical TPM unseal, or a
successful boot on a laptop. Configuration persistence is checked in files,
not by saving a ROM or rebooting firmware. They also do not replace testing the complete
signature/hash verification and recovery paths.

The separate parent-GUI regression uses the real configuration menu in a child
process and checks that the calling GUI reloads the saved option, including when
the child changes it and then exits with an error. Dialogs and USB loaders remain
simulated. It reproduces the stale parent value before the corresponding fix.

To check the same suite against another source tree, set `HEADS_SOURCE_ROOT`
to that tree's absolute path. A tree without this feature is expected to fail.
