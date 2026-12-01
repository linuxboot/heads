# Split-lock / bus-lock detection and Windows HVM crashes

## Problem
This is an x86-only issue: non-x86 platforms such as Talos II (ppc64) have no split-lock detection at all. On x86, Heads boots its own Linux kernel first, which on Intel gen 11+ (Tiger Lake, Alder Lake, Raptor Lake) enables split-lock detection by default (kernel parameter `split_lock_detect`, default `warn`). The setting lives in an MSR (`MSR_TEST_CTRL`) and is not cleared by `kexec`; Xen does not intercept `#AC`, so Windows HVMs crash with `KMODE_EXCEPTION_NOT_HANDLED 0x1E / 0x80000002` (`nt!KeAcquireSpinLockRaiseToDpc` on a misaligned `lock bts`).

Observed in [QubesOS/qubes-issues#11300](https://github.com/QubesOS/qubes-issues/issues/11300): Heads logs `x86/split lock detection: warning about user_space split_locks`; a userspace split-lock probe hangs (exit 124) and `dmesg` reports `x86/split lock detection: #AC: python3/1653 took a split_lock trap at address: 0x7e4bfd078000`. With `split_lock_detect=off` in the Heads payload cmdline, the same probe prints `no split-lock #AC` (exit 0) and Windows HVMs stop BSODing.

Split-lock detection traps locked atomic operations that cross a cache-line boundary via `#AC`; a merely misaligned operand that stays within a single cache line is **not** a split lock. Bus-lock detection is a separate mechanism and is not the cause of this crash: it traps locked accesses to non-writeback memory (or split locked accesses to writeback memory) at user privilege (CPL > 0) via `#DB` on CPUs that implement it; kernel-mode accesses do not generate this `#DB`. Both are controlled by the same `split_lock_detect=` parameter, and `off` disables both.

## References
- https://github.com/linuxboot/heads/issues/2271
- https://github.com/QubesOS/qubes-issues/issues/11300
- https://lists.xenproject.org/archives/html/xen-devel/2026-11/msg02282.html
- https://lists.xenproject.org/archives/html/xen-devel/2026-11/msg02294.html

## Fix in Heads
Pass `split_lock_detect=off` via `CONFIG_LINUX_COMMAND_LINE` in every `config/coreboot-*.config` (and `_defconfig`), so Heads' payload kernel leaves split-lock detection disabled once booted. Note the kernel does still set the split-lock MSR bit briefly while probing the hardware — observed on Linux 6.1.8 even with `split_lock_detect=off` — and then restores it, so the bit is not untouched at every instant; it is only left clear after the probe completes. This is the workaround verified by users (probe test changes from timeout/`took a split_lock trap` to `no split-lock #AC`, exit 0; Windows 10 HVMs run for days).

## Why not a Kconfig toggle on 6.1.x
`CONFIG_X86_BUS_LOCK_DETECT` is not a Kconfig symbol in Linux 6.1.x; split/bus-lock detection there is purely runtime-controlled by the `split_lock_detect=` boot parameter (default `warn` on supporting CPUs). There is no compile-time toggle to disable.

## Kconfig toggle in newer kernels
`CONFIG_X86_BUS_LOCK_DETECT` was introduced in Linux 6.13 by commit
`350afa8a1101f62ce31bc4ed6f69cf4b90ec4fa2`
(`x86/split_lock: Move Split and Bus lock code to a dedicated file`, 2024-08-08),
default `y`, depends on `CPU_SUP_INTEL || CPU_SUP_AMD`.
Full commit URL:
https://git.kernel.org/pub/scm/linux/kernel/git/torvalds/linux.git/commit/?id=350afa8a1101f62ce31bc4ed6f69cf4b90ec4fa2
If Heads bumps to Linux 6.13+, `# CONFIG_X86_BUS_LOCK_DETECT is not set` becomes an alternative only when the initial MSR state is already clear: Linux 6.13 omits `bus_lock.o` (and its MSR-clearing code) when that option is disabled, so it cannot clear split-lock detection enabled by an earlier boot stage. The `split_lock_detect=` command-line parameter is only available on kernel versions that implement it; older kernels such as 5.4.69 do not support `split_lock_detect=`, so this cmdline fix is limited to versions that do.

## Attribution
Xen maintainer Andrew Cooper (xen-devel) distinguishes split-lock/UC-lock *DISABLE* controls (faulting on `#AC`/`#GP`) from the architectural Bus Lock *DETECT* feature (`#DB` / VMExit, ratelimiting). He notes DISABLE controls should be opt-in for whole-stack control; Heads' Linux enables split-lock detection (the `MSR_TEST_CTRL` split-lock `#AC` mechanism) by default, which is inappropriate when booting untrusted/foreign code (e.g. Windows VMs). See [xen-devel msg02294](https://lists.xenproject.org/archives/html/xen-devel/2026-11/msg02294.html).
