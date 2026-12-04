#!/bin/bash
# Sourced by dracut-pre-pivot; isolate all variables, traps and shell options.
# This prepares ordinary shutdown. It never invokes /shutdown or cryptsetup.
(
    set -eu
    umask 077
    export PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C
    holder=''
    stage=''
    holder_mounted=0
    published=0
    log_bound=0
    mounted=0
    reason='preparation interrupted'
    cleanup() {
        local rc=$? cleanup_failed=0
        trap - EXIT
        if [[ $published != 1 ]]; then
            if [[ $log_bound == 1 ]]; then
                umount "$stage/log" || cleanup_failed=1
            fi
            if [[ $mounted == 1 ]]; then
                umount "$stage" || cleanup_failed=1
            fi
        fi
        # Never recursively remove a mount tree, or touch the published mount.
        # A failed unmount can leave private staging in RAM, not a partial exitrd.
        if [[ -n $stage ]]; then
            rmdir "$stage" 2>/dev/null || cleanup_failed=1
        fi
        if [[ $holder_mounted == 1 ]]; then
            umount "$holder" || cleanup_failed=1
        fi
        if [[ -n $holder ]]; then
            rmdir "$holder" 2>/dev/null || cleanup_failed=1
        fi
        if [[ $published != 1 ]]; then
            printf '<3>v56-exitrd: NOT READY: %s (status %s)\n' "$reason" "$rc" >/dev/kmsg || :
            printf 'v56-exitrd: NOT READY: %s\n' "$reason" >&2
        fi
        if [[ $cleanup_failed == 1 ]]; then
            printf '<4>v56-exitrd: staging cleanup incomplete; no forced unmount performed\n' >/dev/kmsg || :
            printf 'v56-exitrd: staging cleanup incomplete; no forced unmount performed\n' >&2
        fi
        exit "$rc"
    }
    trap cleanup EXIT
    trap 'exit 1' HUP INT TERM
    fail() { reason=$1; exit 1; }

    [[ -d /run && ! -L /run ]] || fail '/run is not a real directory'
    [[ $(findmnt -nro FSTYPE -T /run) == tmpfs ]] || fail '/run is not tmpfs'
    # Relabeling for an SELinux-enabled host is deliberately not implemented.
    [[ ! -e /sys/fs/selinux/enforce ]] || fail 'SELinux support requires a separate review'
    read -r bootargs </proc/cmdline || fail 'kernel command line could not be read'
    # dracut-getarg understands quoted argument names; plain shell word
    # splitting below does not. Reject quoted arguments instead of overlooking
    # a quoted emergency-shell override.
    case "$bootargs" in
        *\"*|*\'*) fail 'quoted kernel arguments need a separate review' ;;
    esac
    for arg in $bootargs; do
        case "$arg" in
            rd.break|rd.break=*|rdbreak|rdbreak=*|rd.shell|rd.shell=*|rdshell|rdshell=*|rd.emergency|rd.emergency=*)
                fail 'shutdown debug/emergency override in kernel command line' ;;
        esac
    done
    [[ ! -L /run/initramfs ]] || fail 'initramfs path is a symlink'
    mkdir -p /run/initramfs || fail 'shutdown directory could not be created'
    mountpoint -q /run/initramfs && fail 'another shutdown environment is already mounted'
    [[ ! -e /run/initramfs/bin/sh && ! -L /run/initramfs/bin/sh &&
       ! -e /run/initramfs/shutdown && ! -L /run/initramfs/shutdown ]] || fail 'another shutdown environment already exists'
    # Preserve only the known log directory and the optional preparation marker.
    for path in /run/initramfs/* /run/initramfs/.[!.]* /run/initramfs/..?*; do
        [[ -e $path || -L $path ]] || continue
        case "$path" in
            /run/initramfs/log) [[ -d $path && ! -L $path ]] || fail 'invalid boot log path' ;;
            /run/initramfs/.need_shutdown) [[ -f $path && ! -L $path ]] || fail 'invalid preparation marker' ;;
            *) fail 'unexpected content in existing shutdown directory' ;;
        esac
    done
    # The archive was generated and path-audited at build time; Heads signs the
    # containing initramfs. This hash also detects a mismatched/incomplete copy.
    reason='payload hash check failed'
    (cd /usr/lib/v56-exitrd && sha256sum --status -c payload.sha256) || fail "$reason"

    # Linux forbids MS_MOVE from a shared parent, but allows a private mount
    # to be moved onto a shared destination. Give the payload its own private
    # parent; never change propagation on /, /run or the original boot logs.
    # https://docs.kernel.org/filesystems/sharedsubtree.html (Move semantics)
    holder=$(mktemp -d /run/v56-exitrd-stage.XXXXXX) || fail 'staging directory could not be created'
    mount -t tmpfs -o size=1M,noswap,nodev,nosuid,noexec,mode=0700 tmpfs "$holder" || fail 'could not allocate staging parent'
    holder_mounted=1
    mount --make-rprivate "$holder" || fail 'could not isolate staging parent'
    read -r fs opts propagation < <(findmnt -nro FSTYPE,OPTIONS,PROPAGATION -M "$holder") || fail 'staging parent could not be verified'
    [[ $fs == tmpfs && ,$opts, == *,noswap,* && ,$opts, == *,nodev,* &&
       ,$opts, == *,nosuid,* && ,$opts, == *,noexec,* && $propagation == private ]] || fail 'unexpected staging parent options or propagation'
    stage="$holder/payload"
    mkdir "$stage" || fail 'payload mount directory could not be created'
    reason='could not allocate nonswappable shutdown memory'
    mount -t tmpfs -o size=256M,noswap,nodev,nosuid,mode=0700 tmpfs "$stage" || fail "$reason"
    mounted=1
    read -r fs opts propagation < <(findmnt -nro FSTYPE,OPTIONS,PROPAGATION -M "$stage") || fail 'shutdown memory mount could not be verified'
    [[ $fs == tmpfs && ,$opts, == *,noswap,* && ,$opts, == *,nodev,* &&
       ,$opts, == *,nosuid,* && ,$opts, != *,noexec,* && $propagation == private ]] || fail 'unexpected shutdown memory options or propagation'
    reason='payload extraction failed'
    (cd "$stage" && cpio --quiet --extract --make-directories --no-absolute-filenames < /usr/lib/v56-exitrd/payload.cpio) || fail "$reason"
    reason='shutdown files did not pass integrity checks'
    (cd "$stage" && sha256sum --status -c etc/v56-exitrd/SHA256SUMS) || fail "$reason"
    for path in bin/sh shutdown usr/sbin/cryptsetup usr/sbin/dmsetup; do
        [[ -x $stage/$path ]] || fail "missing shutdown executable: $path"
    done
    for path in secret.key luks etc/crypttab etc/shadow; do
        [[ ! -e $stage/$path && ! -L $stage/$path ]] || fail "unexpected unlock material: $path"
    done
    [[ -d $stage/log && ! -L $stage/log ]] || fail 'invalid payload log directory'
    [[ -f $stage/etc/cmdline.d/00-v56-exitrd.conf ]] || fail 'missing shutdown emergency policy'
    [[ $(cat "$stage/etc/cmdline.d/00-v56-exitrd.conf") == 'rd.shell=0 rd.emergency=poweroff' ]] || fail 'invalid shutdown emergency policy'
    # Do not run a second systemd or the shutdown script as a boot-time test.
    reason='shutdown shell could not start'
    chroot "$stage" /bin/sh -c ':' || fail "$reason"
    if [[ -d /run/initramfs/log ]]; then
        reason='could not preserve existing boot logs'
        mount --bind /run/initramfs/log "$stage/log" || fail "$reason"
        log_bound=1
        # A bind from a shared /run inherits its peer group. Isolate only this
        # new bind so it cannot propagate staging operations to the original.
        mount --make-private "$stage/log" || fail 'could not isolate retained boot log mount'
        [[ $(findmnt -nro PROPAGATION -M "$stage/log") == private ]] || fail 'retained boot log propagation not verified'
    fi
    reason='could not publish complete shutdown environment'
    cp /usr/lib/v56-exitrd/payload.sha256 "$stage/etc/v56-exitrd/READY" || fail 'readiness record could not be created'
    # Keep catchable signals from interrupting the bookkeeping immediately
    # after the atomic move. Cleanup must never mistake publication for failure.
    trap '' HUP INT TERM
    if mount --move "$stage" /run/initramfs; then
        published=1
        mounted=0
        log_bound=0
    else
        trap 'exit 1' HUP INT TERM
        fail "$reason"
    fi
    trap 'exit 1' HUP INT TERM
    printf '<6>v56-exitrd: READY: clean standard shutdown environment retained in RAM\n' >/dev/kmsg || :
) || :
# dracut sources hooks; preserve the caller's shell and normal boot semantics.
# The OR-list suppresses inherited errexit; every critical operation above
# therefore has an explicit failure check instead of depending on set -e.
:
