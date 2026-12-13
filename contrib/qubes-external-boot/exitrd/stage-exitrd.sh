#!/bin/bash
# Dracut sources this hook. The worker owns its traps and temporary mounts.
# The worker checks dracut's view while it can still identify its own mounts.
if [[ ${BASH_SOURCE[0]} != "$0" || ( ${1:-} != --prepare && ${1:-} != --isolated ) ]]; then
    (
        export PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C
        if bash "${BASH_SOURCE[0]}" --prepare "$BASHPID"; then
            printf '<6>v56-exitrd: READY: clean standard shutdown environment retained in RAM\n' >/dev/kmsg || :
            exit 0
        else
            reason="preparation worker exited with status $?"
        fi
        printf '<3>v56-exitrd: NOT READY: %s\n' "$reason" >/dev/kmsg || :
        printf 'v56-exitrd: NOT READY: %s\n' "$reason" >&2
    ) || :
    return 0 2>/dev/null || exit 0
fi

# Only the previously observed root may remain in either namespace. A failed
# query is inconclusive, even when findmnt printed a plausible ID.
bare_published_root() {
    local caller=$1 target=$2 worker_id=$3 caller_root=$4 current
    current=$(findmnt -nro ID -R -M "$target") && [[ $current == "$worker_id" ]] &&
        current=$(findmnt -nro ID,OPT-FIELDS --task "$caller" -R -M "$target") &&
        [[ $current == "$caller_root" ]]
}

caller_mounts_ready() {
    local caller=$1 target=$2 keep_log=$3 rows flags path
    rows=$(findmnt -nro VFS-OPTIONS,TARGET --task "$caller" -R -M "$target") || return 1
    {
        read -r flags path && [[ $path == "$target" && -n $flags && ,$flags, != *,noexec,* ]] || return 1
        if [[ $keep_log == 1 ]]; then
            read -r flags path && [[ $path == "$target/log" ]] || return 1
        fi
        ! read -r flags path
    } <<< "$rows"
}

restore_retained_log() {
    local caller=$1 target=$2 worker_id=$3 caller_root=$4 source=$5
    mount --no-canonicalize --bind "$source" "$stage" || return 1
    if mount --make-private "$stage" &&
       bare_published_root "$caller" "$target" "$worker_id" "$caller_root" &&
       [[ -d $target/log && ! -L $target/log && $target/log -ef /proc/$caller/root$target/log ]] &&
       mount --move "$stage" "$target/log"; then
        return 0
    fi
    umount "$stage" || :
    return 1
}

publish_exitrd() {
    local caller=$1 target=$2 staged_ids root_id current_ids layout caller_layout caller_root
    local view="/proc/$caller/root$target" stock=/proc/self/fd/3 owned=/proc/self/fd/4
    # MS_MOVE preserves the worker's mount IDs. Propagation gives dracut's
    # replica different IDs, but preserves the filesystem, root and log bind.
    staged_ids=$(findmnt -nro ID -R -M "$stage") || return 1
    root_id=${staged_ids%%$'\n'*}
    mount --move "$stage" "$target" || return 1
    published=1
    if [[ $view -ef $owned && $view/log -ef /proc/self/fd/5 && -s $view/.v56-pending/READY ]] &&
       cmp -s /usr/lib/v56-exitrd/payload.sha256 "$view/.v56-pending/READY"; then
        # A mount on another directory can hide verified files. Check the
        # complete list in dracut's namespace, where shutdown will use them.
        if caller_mounts_ready "$caller" "$target" "$log_bound"; then
            # All three public names now resolve together, including in
            # propagated replicas of the same tmpfs. The open fd pins our mount.
            if mv -T -- "$owned/.v56-pending" "$owned/.v56-ready"; then
                return 0
            fi
            reason='could not enable the verified shutdown environment'
        else
            reason='could not confirm an executable shutdown mount tree in dracut'
        fi
    else
        reason='published shutdown root or log is not visible to dracut or its READY record differs'
    fi
    # Stock dracut can safely unpack only into the original directory. Its
    # marker stays beneath this mount and reappears if we can unmount it.
    # A rejected tree has never exposed its entry points or READY, even if
    # it has since become read-only and neither unlink nor unmount is possible.
    exec 5<&-
    if [[ $view -ef $owned ]] &&
       current_ids=$(findmnt -nro ID -R -M "$target") && [[ $current_ids == "$staged_ids" ]] &&
       caller_root=$(findmnt -nro ID,OPT-FIELDS --task "$caller" -R -M "$target") && [[ -n $caller_root ]] &&
       layout=$(findmnt -nro TARGET,MAJ:MIN,FSROOT,OPT-FIELDS -R -M "$target") &&
       caller_layout=$(findmnt -nro TARGET,MAJ:MIN,FSROOT,OPT-FIELDS --task "$caller" -R -M "$target") &&
       [[ $layout == "$caller_layout" ]]; then
        caller_root=${caller_root%%$'\n'*}
        exec 4<&-
        # An ordinary unmount propagates back through shared /run. Refuse an
        # unexpected stack or descendant and leave the original log untouched.
        if [[ $log_bound == 0 ]] || umount "$target/log"; then
            if bare_published_root "$caller" "$target" "$root_id" "$caller_root" && umount "$target"; then
                if [[ $view -ef $stock ]]; then
                    reason+=" (original shutdown directory restored)"
                    return 1
                fi
            elif [[ $log_bound == 1 ]]; then
                # Either the check or the root unmount failed after the log
                # was detached. Recheck both namespaces before returning it.
                if restore_retained_log "$caller" "$target" "$root_id" "$caller_root" "$stock/log"; then
                    reason+="; original boot log restored"
                else
                    reason+="; could not restore the retained boot log"
                fi
            fi
        fi
    fi
    reason+=" (could not safely restore the original shutdown directory)"
    return 1
}

prepare_exitrd() {
    set -eu
    umask 077
    export PATH=/usr/sbin:/usr/bin:/sbin:/bin LC_ALL=C
    holder=''
    stage=''
    holder_mounted=0
    stage_mounted=0
    log_bound=0
    published=0
    reason='preparation interrupted'
    cleanup() {
        local rc=$? cleanup_failed=0
        trap - EXIT
        trap '' HUP INT TERM
        if [[ $published != 1 ]]; then
            # A signal can arrive after mount succeeds but before the shell
            # records its status. Inspect only our private staging paths.
            if [[ -n $stage && -d $stage/log && ! -L $stage/log ]] && { [[ $log_bound == 1 ]] || mountpoint -q -- "$stage/log"; }; then
                umount "$stage/log" || cleanup_failed=1
            fi
            if [[ -n $stage ]] && { [[ $stage_mounted == 1 ]] || mountpoint -q -- "$stage"; }; then
                umount "$stage" || cleanup_failed=1
            fi
        fi
        # Never recursively remove a mount tree, or touch the published mount.
        # A failed unmount can leave private staging in RAM, not a partial exitrd.
        if [[ -n $stage ]]; then
            rmdir "$stage" 2>/dev/null || cleanup_failed=1
        fi
        if [[ -n $holder ]] && { [[ $holder_mounted == 1 ]] || mountpoint -q -- "$holder"; }; then
            umount "$holder" || cleanup_failed=1
        fi
        if [[ -n $holder ]]; then
            rmdir "$holder" 2>/dev/null || cleanup_failed=1
        fi
        if [[ $rc != 0 ]]; then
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
    local fs opts propagation
    read_mount_options() {
        local row
        row=$(findmnt -nro FSTYPE,OPTIONS,PROPAGATION "$@") || return 1
        [[ -n $row && $row != *$'\n'* ]] || return 1
        read -r fs opts propagation <<<"$row"
    }

    [[ -d /run && ! -L /run ]] || fail '/run is not a real directory'
    fs=$(findmnt -nro FSTYPE -T /run) && [[ $fs == tmpfs ]] || fail '/run is not tmpfs'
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
    if mountpoint -q /run/initramfs; then
        fail 'another shutdown environment is already mounted'
    else
        [[ $? == 32 ]] || fail 'could not check the shutdown mount point'
    fi
    [[ ! -e /run/initramfs/bin/sh && ! -L /run/initramfs/bin/sh &&
       ! -e /run/initramfs/shutdown && ! -L /run/initramfs/shutdown ]] || fail 'another shutdown environment already exists'
    # Preserve only the known log directory and the optional preparation marker.
    for path in /run/initramfs/* /run/initramfs/.[!.]* /run/initramfs/..?*; do
        [[ -e $path || -L $path ]] || continue
        case "$path" in
            /run/initramfs/log) [[ -d $path && ! -L $path ]] || fail 'invalid boot log path' ;;
            /run/initramfs/.need_shutdown)
                [[ -f $path && ! -L $path ]] || fail 'invalid preparation marker'
                ;;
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
    # A mount under a shared parent propagates before --make-rprivate can
    # isolate it. Only create staging on a writable, non-sharing RAM mount.
    for parent in /run /usr/lib/v56-exitrd /dev; do
        [[ -d $parent && ! -L $parent ]] || continue
        read_mount_options -T "$parent" || continue
        case "$fs" in tmpfs|ramfs|rootfs|devtmpfs) ;; *) continue ;; esac
        case "$propagation" in private|slave|unbindable) ;; *) continue ;; esac
        [[ ,$opts, == *,rw,* ]] || continue
        if holder=$(mktemp -d "$parent/v56-exitrd-stage.XXXXXX"); then break; fi
        holder=''
    done
    if [[ -z $holder ]]; then
        # The final mount can propagate back to dracut through shared /run.
        # Privatize only the worker's copy of /dev before creating any mount.
        # Replacing this process preserves the PID that receives cancellation.
        reason='no writable non-shared RAM mount for staging'
        [[ $1 == --prepare && -d /dev && ! -L /dev ]] || fail "$reason"
        read_mount_options -M /dev || fail "$reason"
        [[ $fs == tmpfs || $fs == devtmpfs ]] && [[ ,$opts, == *,rw,* && ,$propagation, == *,shared,* ]] ||
            fail "$reason"
        propagation=$(findmnt -nro PROPAGATION -M /run) || fail "$reason"
        [[ ,$propagation, == *,shared,* ]] || fail "$reason"
        exec unshare --mount --propagation unchanged bash -c '
            mount --make-private "$1" || exit 1
            exec bash "$2" --isolated "$3"
        ' stage-exitrd /dev "${BASH_SOURCE[0]}" "$2"
    fi
    mount -t tmpfs -o size=1M,noswap,nodev,nosuid,noexec,mode=0700 tmpfs "$holder" || fail 'could not allocate staging parent'
    holder_mounted=1
    mount --make-rprivate "$holder" || fail 'could not isolate staging parent'
    read_mount_options -M "$holder" || fail 'staging parent could not be verified'
    [[ $fs == tmpfs && ,$opts, == *,noswap,* && ,$opts, == *,nodev,* &&
       ,$opts, == *,nosuid,* && ,$opts, == *,noexec,* && $propagation == private ]] || fail 'unexpected staging parent options or propagation'
    stage="$holder/payload"
    mkdir "$stage" || fail 'payload mount directory could not be created'
    reason='could not allocate nonswappable shutdown memory'
    mount -t tmpfs -o size=256M,noswap,nodev,nosuid,mode=0700 tmpfs "$stage" || fail "$reason"
    stage_mounted=1
    read_mount_options -M "$stage" || fail 'shutdown memory mount could not be verified'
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
        propagation=$(findmnt -nro PROPAGATION -M "$stage/log") && [[ $propagation == private ]] ||
            fail 'retained boot log propagation not verified'
    fi
    reason='could not publish complete shutdown environment'
    # Keep the verified inodes. Relative links still work after the move and
    # after switch-root, including when bin is itself a link to usr/bin.
    local pending="$stage/.v56-pending" ready="$stage/.v56-ready"
    mkdir "$pending" && [[ ! -e $ready && ! -L $ready ]] || fail "$reason"
    ln -L -- "$stage/shutdown" "$pending/shutdown" && ln -L -- "$stage/bin/sh" "$pending/sh" ||
        fail 'could not retain verified shutdown entry points'
    ln -srfT -- "$ready/shutdown" "$stage/shutdown" && ln -srfT -- "$ready/sh" "$stage/bin/sh" &&
        ln -srT -- "$ready/READY" "$stage/etc/v56-exitrd/READY" || fail "$reason"
    cp /usr/lib/v56-exitrd/payload.sha256 "$pending/READY" || fail 'readiness record could not be created'
    [[ -s $pending/READY ]] && cmp -s /usr/lib/v56-exitrd/payload.sha256 "$pending/READY" ||
        fail 'staged READY record differs'
    # Keep the original root and the prepared directories open across MS_MOVE.
    # Scoped redirections also release partial acquisitions if an open fails.
    # Ignore catchable signals until publication or rollback has finished.
    trap '' HUP INT TERM
    publish_exitrd "$2" /run/initramfs 3</run/initramfs 4<"$stage" 5<"$stage/log" || fail "$reason"
}
prepare_exitrd "$1" "${2:-$PPID}"
