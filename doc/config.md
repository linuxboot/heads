# Heads Configuration Variables

For module inclusion, see [modules.md](modules.md).  For the selected
architecture and resulting output tree/package, see
[architecture.md](architecture.md#supported-architectures) and
[build-artifacts.md](build-artifacts.md#architecture-specific-output-layout).

Heads contains a number of configuration variables.

All variables can be set at build time.
(Variables used only at runtime can still be set at build time, this changes the default runtime setting.)
However some variables can _only_ be set at build time, they cannot be changed later.

## User Settings

These variables are explicit user settings managed via the Heads menus.
Setting any of these at build time sets the default setting.

| Variable | Purpose |
|---|---|
| CONFIG_AUTO_BOOT_TIMEOUT | Whether to boot automatically, and how long to wait if so.  Empty disables automatic boo.  A positive integer is the number of seconds to wait before booting automatically. |
| CONFIG_AUTOMATIC_POWERON | Whether to power on automatically after power loss.  Only available if board provides CONFIG_SUPPORT_AUTOMATIC_POWERON. |
| CONFIG_BASIC | 'Basic' mode - no tamper evident boot. |
| CONFIG_BASIC_NO_AUTOMATIC_DEFAULT | In Basic mode: By default, Basic mode detects the default boot option during boot, so it does not need to be updated when the OS boot options change.  Enabling this setting uses a manually-specified boot option instead. |
| CONFIG_BASIC_USB_AUTOBOOT | In Basic mode: Causes Heads to boot to a bootable USB flash drive by default if inserted.  Allows headless systems to perform OS recovery using appropriate bootable images designed for network recovery. |
| CONFIG_BOOT_USB_STORAGE | Load USB controllers and storage drivers before normal `/boot` discovery or selection. Disabled when unset or `n`. This is separate from Basic mode USB autoboot and the live USB/ISO boot path. |
| CONFIG_BOOT_USB_REMOVE_PAUSE | On a Xen boot from USB, pause so you can unplug the drive before Xen starts. Requires `CONFIG_BOOT_USB_STORAGE=y`. Disabled by default. |

:point_right: TODO: document these:

```
CONFIG_BOOT_DEV
CONFIG_DEBUG_OUTPUT
CONFIG_ENABLE_FUNCTION_TRACING_OUTPUT
CONFIG_FINALIZE_PLATFORM_LOCKING
CONFIG_RESTRICTED_BOOT
CONFIG_ROOT_CHECK_AT_BOOT
CONFIG_ROOT_DEV
CONFIG_ROOT_DIRLIST
CONFIG_USE_BLOB_JAIL
CONFIG_USER_USB_KEYBOARD
```

### USB storage for /boot

For an installed OS whose `/boot` partition is on a USB drive, enable
**USB storage for /boot** under **Options -> Change configuration settings**,
then use **Change the /boot device** to select its partition. Connect the drive
and unlock any hardware encryption before selecting it or starting Heads.
Save the configuration through the normal menu to keep the setting across
reboots. Boards can also set `CONFIG_BOOT_USB_STORAGE=y` as a build-time default.

The option uses the existing USB controller and storage loaders. It does not
enable USB keyboards or select the separate live USB/ISO boot path. Successful
loading continues through normal boot verification and TPM unsealing.
It does enable USB storage probing and filesystem parsing during Heads boot,
so leave it disabled if `/boot` does not need USB storage.

With this option enabled, initial boot-device discovery in the normal and
Basic GUIs gives the configured partition up to eight one-second waits.
This includes time spent waiting for its device node, capacity or read-only
mount to become ready, even if an internal boot disk is already available.
A valid configured partition is used immediately. If it has no boot tree,
Heads scans other disks immediately and can use the remaining polls for USB
partitions that appear later. If loading the optional USB drivers fails,
the GUIs report the failure and scan the available disks without waiting for
keyboard input or polling USB.
Later, **Show OS boot menu** in either GUI tries the selected
partition immediately. The generic console script waits for the configured
device when USB setup succeeds. If the optional drivers fail to load, it warns
and still tries to mount the configured `/boot` read-only. It enters recovery
if that mount fails.

If your OS can start with the drive unplugged, you can also enable
**pause to remove USB /boot before Xen** in the same menu. When `/boot` is
mounted directly from a USB drive, Heads loads Xen, the kernel and the initramfs
into memory, then unmounts `/boot`. At the prompt, unplug the drive and press
Enter to start Xen. If the unmount fails, Heads stops and asks you to leave the
drive connected. An internal `/boot` starts Xen without the prompt.

When you start an OEM reset with USB storage enabled and a `/boot` device
configured, Heads checks that partition for existing trust metadata before
proceeding. If the partition cannot be read or a different device is mounted
on `/boot`, the reset stops. If the configured partition is readable but has
no boot tree, Heads skips boot configuration and signing. When signing is
enabled, the reset uses only the configured partition and keeps its directory
open while it writes the boot hashes and signature. If signing or signature
verification aborts, Heads attempts to restore that same mount to read-only.

With no configured device, or when opening **Change the /boot device**, the
loader waits for any USB storage only when it first loads the storage module.
If the drive is missing, still locked, or appears late, connect and unlock it,
then retry device selection. Disabling this setting stops automatic loading on
later scans. Reboot to unload drivers already active in this session.

Module loads are measured into PCR 5, and a saved configuration change affects
PCR 7. Existing TPM secrets may need resealing after a firmware or configuration
change. See [TPM sealing policies](tpm.md#sealing-policies). This option does not
change the OS initramfs, embed a detached LUKS header, or change Qubes USB
controller assignment; those are separate parts of the OS setup.

## Build configuration

These variables are configure the firmware build.
Many are also available at runtime.
These are not intended to be changed in user config.

| Variable | Purpose |
|---|---|
| CONFIG_TARGET_ARCH | Build architecture and output-tree selector (`x86` or `ppc64`).  It defaults to `x86`; a non-x86 board config overrides it.  It selects the musl/Linux target and `build/<arch>/` layout and is not a runtime setting. |
| CONFIG_LINUX_BUNDLED | Bundles the decompressed initrd into the Linux image.  Used by ppc64/Talos II for `zImage.bundled`; x86 uses a separate `initrd.cpio.xz`. |
| CONFIG_BOARD | Internal name of the board being built.  Avoid testing this for specific boards in initrd/, instead add a customization point and override it with boards/<name>/initrd/bin/<file>.sh.  (For example, boards/librem_mini_v2/initrd/bin/board-init.sh.) |
| CONFIG_BOARD_NAME | Display name of the board being built.  Use this to show the board name to the user. |
| CONFIG_BRAND_NAME | Brand name to use to refer to the firmware itself.  Upstream, this is "Heads".  For example, "Heads main menu", "Enable Heads debug tracing", etc.  Distributions can override this to their specific brand name (usually in site-local/config). |

## Feature support

These variables enable features that can be controlled by the user.
Usually, they require some board-specific support.
These are not intended to be changed in user config.

| Variable | Purpose |
|---|---|
| CONFIG_REQUIRE_USB_KEYBOARD | Board must always have USB input support, there is no other input method.  This hides the USB keyboard support setting from the config GUI, and CONFIG_USER_USB_KEYBOARD is ignored. |
| CONFIG_SUPPORT_AUTOMATIC_POWERON | Board supports powering on automatically after power loss.  The board must provide /bin/set_ec_poweron.sh to control this setting.  User can set CONFIG_AUTOMATIC_POWERON from the config GUI. |
| CONFIG_SUPPORT_BLOB_JAIL | Board supports the firmware blob jail to provide nonfree device firmware to the OS kernel.  The board must provide relevant device firmware.  User can set CONFIG_USE_BLOB_JAIL from the config GUI. |

## Module Variables

These variables enable modules or functions of modules, usually adding output from that module to the initrd.
These are not intended to be changed in user config.
(A few might work when overridden to 'n', but this is not intentionally supported.)

| Variable | Purpose |
|---|---|
| CONFIG_BASH | Bash shell.  Most of Heads requires this. |
| CONFIG_BUSYBOX | BusyBox userspace tools.  Alternative is CONFIG_UROOT |
| CONFIG_CAIRO | Cairo libraries, needed by fbwhiptail. |
| CONFIG_COREBOOT | coreboot is the base firmware that loads Heads.  Alternative is CONFIG_LINUXBOOT |
| CONFIG_CRYPTSETUP2 | cryptsetup2 tools (used for LUKS) |
| CONFIG_DROPBEAR | DropBear SSH server (for debug / troubleshooting) |
| CONFIG_FBWHIPTAIL | fbwhiptail, framebuffer-based graphical whiptail implementation.  Alternative is CONFIG_NEWT |

:point_right: TODO: document these:

```
CONFIG_CRYPTSETUP
CONFIG_EXFATPROGS
CONFIG_FLASHPROG
CONFIG_FLASHPROG_AST1100
CONFIG_FLASHROM
CONFIG_FLASHTOOLS
CONFIG_FROTZ
CONFIG_GPG2
CONFIG_HOTPKEY
CONFIG_IO386
CONFIG_IOPORT
CONFIG_KBD
CONFIG_KBD_DEVTOOLS
CONFIG_KBD_EXTRATOOLS
CONFIG_KBD_LOADKEYS
CONFIG_KEXEC
CONFIG_LINUXBOOT
CONFIG_LINUX_AHCI
CONFIG_LINUX_ATA
CONFIG_LINUX_BCM
CONFIG_LINUX_COMMAND_LINE
CONFIG_LINUX_CONFIG
CONFIG_LINUX_E1000
CONFIG_LINUX_E1000E
CONFIG_LINUX_IGB
CONFIG_LINUX_MEGARAID
CONFIG_LINUX_MEI
CONFIG_LINUX_MMC_SDHCI_PCI
CONFIG_LINUX_MLX4
CONFIG_LINUX_NVME
CONFIG_LINUX_SCSI_GDTH
CONFIG_LINUX_SFC
CONFIG_LINUX_USB
CONFIG_LINUX_USB_COMPANION_CONTROLLER
CONFIG_LINUX_VERSION
CONFIG_LVM2
CONFIG_MBEDTLS
CONFIG_MSRTOOLS
CONFIG_MUSL
CONFIG_NEWT
CONFIG_NKSTORECLI
CONFIG_OPENSSL
CONFIG_PCIUTILS
CONFIG_POWERPC_UTILS
CONFIG_PURISM_BLOBS
CONFIG_QRENCODE
CONFIG_SLANG
CONFIG_SYSCTL
CONFIG_TPM2_TOOLS
CONFIG_TPM2_TSS
CONFIG_UROOT
CONFIG_UTIL_LINUX
CONFIG_ZLIB
CONFIG_ZSTD
```

## Historical

These variables are no longer used, except possibly in a migration for older settings.
Remember that these could still exist in user configs, so avoid reusing the name for a future variable.

| Variable | Purpose |
|---|---|
| CONFIG_PUREBOOT_BASIC | Migrated to CONFIG_BASIC. |
| CONFIG_SUPPORT_USB_KEYBOARD | All builds now include USB keyboard support. |
| CONFIG_USB_KEYBOARD | This was a build-time setting when USB keyboard support could only be enabled at build time.  When this became a runtime setting, the existing variable name was not reused to avoid confusing older firmware if a user would downgrade.  (CONFIG_USER_USB_KEYBOARD is the user-controlled setting, CONFIG_REQUIRE_USB_KEYBOARD indicates that a board requires USB keyboard all the time.) |

# Updating this document

Use `bin/find_undocumented_config.sh` to find CONFIG_ variables that haven't been documented yet.
It has some exclusions to avoid lots of false matches against subproject configs, etc., see the script implementation.

<!--

A few other spurious non-Heads variables get picked up by bin/find_undocumented_config.sh.

List them here to silence them from output.

CONFIG_PREFIX: from modules/busybox

-->
