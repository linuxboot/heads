#!/bin/bash
# Independent addon: the existing datashur-maint module remains unchanged.
# Optional until the tested integration is explicitly enabled. Installing this
# directory alone must not change unrelated kernel updates during the trial.
check() { return 255; }
depends() { echo 'datashur-maint'; return 0; }
installkernel() {
    if [[ ${kernel_only:-} == yes ]]; then
        dfatal 'V56 exitrd requires a full initramfs build to include the shutdown tools.'
        return 1
    fi
}
v56_exitrd_check_includes() {
    local dest target name protected src previous has_alias idx
    local -a alias_roots=()
    for idx in "${!include_target[@]}"; do
        dest=${include_target[idx]}
        IFS= read -r -d '' target < <(readlink -mz -- "$initdir/$dest") || return 1
        # inst_hook installs under /var. An overlay above the compatibility
        # link at /lib/dracut/hooks can reach the same pre-pivot hook.
        for name in etc/crypttab luks/header.img usr/lib/v56-exitrd/{payload.cpio,payload.sha256,metadata.json} \
                var/lib/dracut/hooks/pre-pivot/98-stage-exitrd.sh lib/dracut; do
            protected=$(readlink -m -- "$initdir/$name") || return 1
            if [[ $protected == "$target" || $protected == "$target/"* ]]; then
                dfatal "V56 exitrd: --include target '$dest' overlaps the shutdown payload or its boot hook."
                return 1
            fi
        done
        # Current maintenance already inspected the individual source members.
        # With a legacy library, only admit independent directory trees when
        # a source supplies links. No new helper is required on the old host.
        src=${include_src[idx]:-}
        [[ -n $src && -n $dest ]] || continue
        declare -F ds_guard_include_layout >/dev/null && continue
        [[ $target == "$initdir/"* ]] || { dfatal '--include escapes the build tree'; return 1; }
        include_target[idx]=/${target#"$initdir/"}
        [[ $dest != */ ]] || include_target[idx]+=/
        for previous in "${alias_roots[@]}"; do
            if [[ $target == "$previous" || $target == "$previous/"* || $previous == "$target/"* ]]; then
                dfatal '--include overlaps an earlier source containing links on this legacy installation'
                return 1
            fi
        done
        if [[ -d $src ]]; then
            [[ -z ${dracutsysrootdir:-} || ( $dracutsysrootdir == / && $src == /* ) ]] || {
                dfatal '--include source and sysroot differ'; return 1;
            }
            if [[ -d $target ]]; then
                has_alias=$(find "$target" \( -type l -o -type f -links +1 \) -printf x -quit) || return 1
                [[ -z $has_alias ]] || { dfatal '--include destination tree contains links'; return 1; }
            fi
            has_alias=$(find -H "$src" -type l -printf x -quit) || return 1
            [[ -z $has_alias ]] || alias_roots+=("$target")
        elif [[ -L $src ]]; then
            alias_roots+=("$target")
        fi
    done
    return 0
}
v56_exitrd_finish_work() {
    local work=$1 saved
    rm -f -- "$work/builder/raw.cpio" "$work/payload.cpio" &&
        rm -rf -- "$work/builder/tmp" || return 1
    if [[ -z ${V56_EXITRD_SCRATCH:-} ]]; then
        # The outer dracut EXIT trap owns the work until only diagnostics
        # remain. Preserve those under a fresh private name in maintenance RAM.
        if saved=$(mktemp -d "$DS_RAM/tmp/v56-exitrd.XXXXXX"); then
            mv -T -- "$work" "$saved" && return 0
            rmdir -- "$saved" || :
        fi
        dwarn "V56 exitrd: could not retain diagnostic files from $work"
    fi
    return 0
}
v56_exitrd_fatal() {
    # A controlled trial removes its scratch after stopping its entire group.
    if [[ -n ${1:-} && -z ${V56_EXITRD_SCRATCH:-} ]]; then
        v56_exitrd_finish_work "$1"
    fi
    dfatal 'V56 exitrd: incomplete shutdown payload; image build aborted.'
    # dracut103 does not act on module_install's return status. Returning 1
    # would allow a seemingly successful candidate without the new component.
    exit 1
}
install() {
    local work work_parent scratch dracut_tmp
    local -a builder_options=()
    . /usr/local/lib/datashur-maint/common.sh || v56_exitrd_fatal
    if declare -F ds_build_lock >/dev/null; then
        ds_build_lock || v56_exitrd_fatal
    else
        # The standalone installer also supports older datashur libraries.
        # Their build guard accepts UEFI containers and driverless boot images.
        if [[ ${uefi:-} == yes ]]; then
            dfatal 'V56 exitrd requires a standalone initramfs; disable UEFI image generation.'
            exit 1
        fi
        if [[ ${no_kernel:-} == yes ]]; then
            dfatal 'V56 exitrd requires a full boot image; disable --no-kernel.'
            exit 1
        fi
        # Direct dracut and the controlled trial still use the same lock inode.
        local lock=/run/datashur-maint.lock fd=${DS_LOCK_FD:-} inherited saved_umask
        [[ ! -L $lock && ( ! -e $lock || -f $lock ) ]] || v56_exitrd_fatal
        if [[ -e $lock && $(stat -Lc '%u:%a:%h' "$lock") != "$EUID:600:1" ]]; then
            dfatal 'Invalid maintenance lock file. For a legacy public lock, stop maintenance, reboot and retry on fresh /run.'
            v56_exitrd_fatal
        fi
        if [[ ! $fd =~ ^[0-9]+$ || ! /proc/self/fd/$fd -ef $lock ]]; then
            # Older CLIs pass the locked open file description to dracut
            # without exporting its number. A second open cannot reuse it.
            fd=
            for inherited in /proc/self/fd/[0-9]*; do
                if [[ $inherited -ef $lock ]] && flock -n "${inherited##*/}"; then
                    fd=${inherited##*/}
                    break
                fi
            done
            if [[ -z $fd ]]; then
                saved_umask=$(umask)
                umask 077
                exec {fd}>>"$lock" || v56_exitrd_fatal
                umask "$saved_umask"
            fi
        fi
        [[ $(stat -Lc '%u:%a:%h' "/proc/self/fd/$fd") == "$EUID:600:1" ]] || {
            dfatal 'Invalid maintenance lock file. For a legacy public lock, stop maintenance, reboot and retry on fresh /run.'
            v56_exitrd_fatal
        }
        flock -n "$fd" || v56_exitrd_fatal
        # Legacy datashur libraries lack the private-lock check. The current
        # trial's exclusive creator may already have established provenance.
        if ! command cmp -s -- "/proc/self/fd/$fd" <(printf '%s\n' 'datashur-maint: created private v1'); then
            /usr/bin/python3 -I - "$fd" <<'PY_LOCK' || v56_exitrd_fatal
import fcntl, signal, sys
signal.signal(signal.SIGIO, signal.SIG_IGN)
fd = int(sys.argv[1])
try:
    fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_WRLCK)
    fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_UNLCK)
except OSError as exc:
    sys.exit(f'Cannot verify private maintenance lock. Close other users of the lock or reboot '
             f'and start the updated tool first. {exc}')
PY_LOCK
        fi
        export DS_LOCK_FD=$fd
    fi
    ds_build_guard || v56_exitrd_fatal
    v56_exitrd_check_includes || v56_exitrd_fatal
    dracut_tmp=$(readlink -e -- "${DRACUT_TMPDIR:-}") || v56_exitrd_fatal
    [[ -d $dracut_tmp && $dracut_tmp == "$DS_RAM/tmp/"* ]] || v56_exitrd_fatal
    work_parent=$dracut_tmp
    if [ -n "${V56_EXITRD_SCRATCH:-}" ]; then
        # A controlled trial owns this parent and removes it after stopping the
        # whole build process group, including when SIGKILL bypasses fatal().
        scratch=$(readlink -e -- "$V56_EXITRD_SCRATCH") || v56_exitrd_fatal
        [[ -d $scratch && $scratch == "$DS_RAM/tmp/"* && $dracut_tmp == "$scratch/"* ]] || v56_exitrd_fatal
        work_parent=$scratch
        builder_options=(--supervised)
    fi
    work=$(mktemp -d "$work_parent/v56-exitrd.XXXXXX") || v56_exitrd_fatal
    # The builder creates a separate generic environment, never a copy of this
    # initdir (which contains the detached LUKS header).
    /usr/bin/python3 -I /usr/local/lib/v56-exitrd/payload-builder.py build \
        --work "$work" --output "$work/payload.cpio" \
        --manifest "$work/metadata.json" --kernel "$kernel" "${builder_options[@]}" || v56_exitrd_fatal "$work"
    inst_dir /usr/lib/v56-exitrd || v56_exitrd_fatal "$work"
    inst_simple "$work/payload.cpio" /usr/lib/v56-exitrd/payload.cpio || v56_exitrd_fatal "$work"
    inst_simple "$work/metadata.json" /usr/lib/v56-exitrd/metadata.json || v56_exitrd_fatal "$work"
    (cd "$work" && sha256sum payload.cpio) > "$initdir/usr/lib/v56-exitrd/payload.sha256" || v56_exitrd_fatal "$work"
    inst_multiple bash cpio sha256sum cmp mount umount mountpoint findmnt unshare \
        mkdir rmdir mktemp chroot cat cp ln mv rm || v56_exitrd_fatal "$work"
    inst_hook pre-pivot 98 "$moddir/stage-exitrd.sh" || v56_exitrd_fatal "$work"
    # The installed payload and its checksum are complete. Keep the small
    # diagnostics, without retaining a second pair of archives for each build.
    v56_exitrd_finish_work "$work" || v56_exitrd_fatal
}
