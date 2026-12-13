#!/bin/bash
# V56 only. No secrets are stored in this file.
DS_BOOT_UUID='<DS_BOOT_UUID>'
DS_ROOT_UUID='<DS_ROOT_UUID>'
DS_DATA_PARTUUID='<DS_DATA_PARTUUID>'
DS_HEADER_PARTUUID='<DS_HEADER_PARTUUID>'
DS_RAM=/run/datashur-maint
DS_HEADER_BYTES=33554432

ds_error() { printf 'DATASHUR: %s\n' "$*" >&2; return 1; }

ds_host() {
    [[ $EUID == 0 ]] || { ds_error 'Run in dom0 with sudo.'; return 1; }
    [[ $(findmnt -nr -M / -o UUID) == "$DS_ROOT_UUID" ]] || {
        ds_error 'This is not the expected V56 root filesystem.'; return 1;
    }
}

# Stacked mounts can share a target. The first findmnt row may be hidden.
ds_mount_record() {
    local ds_record
    ds_record=$(findmnt -nr -M "$1" -o "$2") || return 1
    [[ -n $ds_record && $ds_record != *$'\n'* ]] || return 1
    printf '%s\n' "$ds_record"
}

ds_boot() {
    local ds_uuid ds_fs ds_opts ds_root
    read -r ds_uuid ds_fs ds_opts ds_root < <(ds_mount_record /boot UUID,FSTYPE,OPTIONS,FSROOT) &&
        [[ $ds_uuid == "$DS_BOOT_UUID" && $ds_fs == ext4 && $ds_root == / && ,$ds_opts, == *,rw,* ]] || {
        ds_error '/boot must be the expected datAshur filesystem, mounted read/write.'; return 1;
    }
}

# Validate the mount of an already-open directory, not its pathname after a
# possible unmount/remount. fdinfo preserves the identity even for an overmount.
ds_boot_fd() {
    local ds_id ds_uuid ds_fs ds_opts ds_root ds_owner ds_mode
    ds_id=$(awk '$1 == "mnt_id:" {print $2}' "/proc/self/fdinfo/$1") || return 1
    [[ $ds_id =~ ^[0-9]+$ ]] || return 1
    read -r ds_uuid ds_fs ds_opts ds_root < <(
        findmnt -rn -o ID,UUID,FSTYPE,OPTIONS,FSROOT |
            awk -v id="$ds_id" '$1 == id {print $2, $3, $4, $5}'
    ) && [[ $ds_uuid == "$DS_BOOT_UUID" && $ds_fs == ext4 && $ds_root == / && ,$ds_opts, == *,rw,* ]] || {
        ds_error 'The opened BOOT directory is not on the expected writable datAshur filesystem.'; return 1;
    }
    # ds_host requires EUID 0. On ext4 the group mode bits include the POSIX ACL mask.
    read -r ds_owner ds_mode < <(stat -Lc '%u %a' -- "/proc/self/fd/$1") &&
        [[ $ds_owner == "$EUID" ]] && (( (8#$ds_mode & 022) == 0 )) || {
        ds_error 'The BOOT directory must be root-owned and writable only by root.'; return 1;
    }
}

ds_swap() {
    local ds_device ds_rest ds_name ds_backing
    while read -r ds_device ds_rest; do
        [[ $ds_device == Filename ]] && continue
        ds_device=$(readlink -e -- "$ds_device") || {
            ds_error 'Cannot identify an active swap device.'; return 1;
        }
        [[ $ds_device =~ ^/dev/zram[0-9]+$ ]] || {
            ds_error 'Disk-backed swap detected: maintenance stopped.'; return 1;
        }
        ds_name=${ds_device##*/}
        if [[ -e /sys/block/$ds_name/backing_dev ]]; then
            read -r ds_backing < "/sys/block/$ds_name/backing_dev" || return 1
            [[ $ds_backing == none ]] || {
                ds_error 'Zram has a writeback device: maintenance stopped.'; return 1;
            }
        fi
    done < /proc/swaps
}

ds_ram() {
    local ds_target ds_fs ds_opts
    [[ ! -L $DS_RAM && -d $DS_RAM ]] || { ds_error 'RAM workspace missing or invalid.'; return 1; }
    read -r ds_target ds_fs ds_opts < <(ds_mount_record "$DS_RAM" TARGET,FSTYPE,OPTIONS) &&
        [[ $ds_target == "$DS_RAM" && $ds_fs == tmpfs && ,$ds_opts, == *,noswap,* ]] || {
        ds_error 'The dedicated tmpfs with noswap is required.'; return 1;
    }
    [[ $(stat -c '%u:%a' -- "$DS_RAM") == 0:700 ]] || {
        ds_error 'The RAM workspace must be owned by root with permissions 700.'; return 1;
    }
}

ds_crypttab() {
    local ds_line ds_expected ds_ramline
    ds_line=$(awk 'NF && $1 !~ /^#/ {print $1, $2, $3, $4}' /etc/crypttab) || return 1
    ds_expected="qubes_crypt /dev/disk/by-partuuid/$DS_DATA_PARTUUID none luks,header=/dev/disk/by-partuuid/$DS_HEADER_PARTUUID,x-initrd.attach"
    ds_ramline="qubes_crypt /dev/disk/by-partuuid/$DS_DATA_PARTUUID none luks,header=/luks/header.img,x-initrd.attach"
    [[ $ds_line == "$ds_expected" || $ds_line == "$ds_ramline" ]] || {
        ds_error 'crypttab differs from the expected configuration: review it before proceeding.'; return 1;
    }
}

ds_image_crypttab() {
    printf 'qubes_crypt /dev/disk/by-partuuid/%s none luks,header=/luks/header.img,x-initrd.attach\n' "$DS_DATA_PARTUUID"
}

ds_kernel() {
    local ds_image=${2:-/boot/vmlinuz-$1}
    [[ $1 =~ ^[a-zA-Z0-9][a-zA-Z0-9._+-]*$ ]] || { ds_error 'Invalid kernel version.'; return 1; }
    # kernel-install may supply a symlink as its source before copying to BOOT.
    [[ -f $ds_image && -s $ds_image && ( -n ${2:-} || ! -L $ds_image ) && -d /lib/modules/$1 ]] || {
        ds_error 'The dom0 kernel or its modules are missing from the expected paths.'; return 1;
    }
}

ds_header_device() {
    local ds_device=$1 ds_uuid ds_mapping
    [[ $ds_device == /dev/* && -b $ds_device ]] || { ds_error 'Specify the HEADER block device attached to dom0.'; return 1; }
    [[ $(blockdev --getsize64 "$ds_device") == "$DS_HEADER_BYTES" ]] || {
        ds_error 'The HEADER block device must be 32 MiB in size.'; return 1;
    }
    cryptsetup isLuks "$ds_device" || { ds_error 'The block device does not contain a readable LUKS header.'; return 1; }
    ds_uuid=$(cryptsetup luksUUID "$ds_device") || return 1
    [[ $ds_uuid =~ ^[a-fA-F0-9-]{36}$ ]] || { ds_error 'Invalid LUKS UUID.'; return 1; }
    ds_mapping=$(dmsetup info -c --noheadings -o uuid qubes_crypt) || return 1
    ds_mapping=${ds_mapping//[[:space:]]/}
    [[ $ds_mapping == "CRYPT-LUKS2-${ds_uuid//-/}-qubes_crypt" ]] || {
        ds_error 'The header does not match the open qubes_crypt volume.'; return 1;
    }
}

ds_fresh_header() {
    local ds_device
    ds_ram || return 1
    [[ -f $DS_RAM/source-device && ! -L $DS_RAM/source-device &&
       -f $DS_RAM/header.img && ! -L $DS_RAM/header.img ]] || {
        ds_error 'Prepare the temporary header copy first.'; return 1;
    }
    read -r ds_device < "$DS_RAM/source-device" || return 1
    ds_header_device "$ds_device" || return 1
    [[ $(stat -c %s "$DS_RAM/header.img") == "$DS_HEADER_BYTES" ]] || return 1
    cmp -s -n "$DS_HEADER_BYTES" -- "$ds_device" "$DS_RAM/header.img" || {
        ds_error 'Header changed or USB unavailable: run prepare again.'; return 1;
    }
}

# Controlled trials may stage one image in a private directory on the same
# dedicated RAM mount as the dracut work tree.
ds_trial_output() {
    local ds_stage=${V56_EXITRD_SCRATCH:-}
    [[ ${ds_stage##*/} == exitrd-scratch-* && ${ds_stage%/*} == "$DS_RAM/tmp" &&
       $1 == "$ds_stage/prova-$2.img" && $3 == "$1" && ! -e $1 && ! -L $1 &&
       $(readlink -e -- "${DRACUT_TMPDIR:-}") == "$ds_stage/"* &&
       $(readlink -e -- "$ds_stage") == "$ds_stage" &&
       $(stat -c '%u:%a' -- "$ds_stage") == 0:700 &&
       $(findmnt -nr -T "$ds_stage" -o TARGET) == "$DS_RAM" ]]
}

# Dracut creates the source with umask 077, then cp uses its mode for a new
# destination. A default ACL at both steps can override the umask. Only that
# case needs a kernel mode check; both probe files are empty and unnamed.
ds_new_image_private() {
    python3 -I - "$DRACUT_TMPDIR" "$1" <<'PY'
import os
import sys

def creation_mode(directory, mode):
    fd = os.open(directory, os.O_TMPFILE | os.O_WRONLY, mode)
    try:
        return os.fstat(fd).st_mode & 0o777
    finally:
        os.close(fd)

work, destination = sys.argv[1:]
if all("system.posix_acl_default" in os.listxattr(path) for path in (work, destination)):
    os.umask(0o077)
    source_mode = creation_mode(work, 0o666)
    if source_mode & 0o077:
        sys.exit(bool(creation_mode(destination, source_mode) & 0o077))
PY
}

ds_existing_image_private() {
    local owner mode links
    read -r owner mode links < <(stat -c '%u %a %h' -- "$1") &&
        [[ $owner == "$EUID" && $links == 1 ]] && (( (8#$mode & 077) == 0 ))
}

# A bind mount can redirect a write despite a valid parent mount. Only
# mountpoint's documented "not a mount point" status permits an existing entry.
ds_plain_entry() {
    local ds_path=$1 ds_kind=$2
    [[ ! -L $ds_path ]] || return 1
    if [[ -e $ds_path ]]; then
        test "$ds_kind" "$ds_path" || return 1
        if mountpoint -q -- "$ds_path"; then
            return 1
        else
            [[ $? == 32 ]]
        fi
    fi
}

ds_tmp_output_mount() {
    [[ $(findmnt -nr -T "${1%/*}" -o "$2") == "$3" ]] && ds_plain_entry "$1" -f
}

ds_output() {
    local ds_out ds_stage ds_boot_output_fd ds_destination
    local ds_boot_image="/boot/initramfs-$2.img"
    ds_out=$(readlink -m -- "$1") || return 1
    if [[ -n ${ds_requested_image:-} ]]; then
        [[ ! -L $ds_requested_image && $(readlink -m -- "$ds_requested_image") == "$ds_out" ]] || {
            ds_error 'The requested output is a symlink or has changed.'; return 1;
        }
    fi
    if [[ -z ${ds_requested_image:-} || ${ds_requested_image:-} == "${rebuild_file:-}" ]] &&
       [[ -L $ds_boot_image && $(readlink -m -- "$ds_boot_image") == "$ds_out" ]]; then
        # A default output or --rebuild can reach us already resolved, even
        # without an explicit outfile at configuration time.
        ds_error 'Cannot distinguish the BOOT output symlink from its target.'; return 1
    fi
    if [[ -n ${V56_EXITRD_SCRATCH:-} && $1 == "$V56_EXITRD_SCRATCH/prova-$2.img" ]]; then
        ds_trial_output "$1" "$2" "$ds_out" || { ds_error 'Invalid trial staging destination.'; return 1; }
        return 0
    fi
    case "$ds_out" in
        "/boot/initramfs-$2.img")
            exec {ds_boot_output_fd}< /boot || return 1
            ds_boot_fd "$ds_boot_output_fd" || return 1
            ds_destination="/proc/$BASHPID/fd/$ds_boot_output_fd/initramfs-$2.img"
            if [[ -e $ds_destination || -L $ds_destination ]]; then
                [[ -f $ds_destination && ! -L $ds_destination ]] || {
                    ds_error 'The BOOT output must be a regular file.'; return 1;
                }
                if mountpoint -q -- "$ds_destination"; then
                    ds_error 'The BOOT output file is a mount point.'; return 1;
                else
                    # util-linux mountpoint returns 32 for a non-mount point.
                    [[ $? == 32 ]] || { ds_error 'Cannot check the BOOT output file mount.'; return 1; }
                fi
                ds_existing_image_private "$ds_destination" || {
                    ds_error 'The BOOT output must be a private root-owned file with a single link.'; return 1;
                }
                # Another build may have published after dracut's own existence check.
                [[ -n ${force:-} ]] || { ds_error 'The BOOT image exists; use --force to replace it.'; return 1; }
            elif ! ds_new_image_private "${ds_destination%/*}"; then
                ds_error 'Cannot guarantee a private new BOOT image with the current default ACL.'; return 1
            fi
            # Dracut 103 normalizes outfile before installing modules, then
            # uses it unchanged for its final copy. Keep this directory open.
            outfile=$ds_destination
            return 0 ;;
        "$DS_RAM/prova-$2.img")
            ds_tmp_output_mount "$ds_out" TARGET "$DS_RAM" || {
                ds_error 'The candidate output must be on the dedicated RAM workspace mount.'; return 1;
            }
            [[ ! -e $ds_out || -n ${force:-} ]] || {
                ds_error 'The RAM candidate exists; use --force to replace it.'; return 1;
            }
            return 0 ;;
    esac
    ds_stage=${KERNEL_INSTALL_STAGING_AREA:-}
    if [[ $ds_stage =~ ^/tmp/kernel-install\.staging\.[a-zA-Z0-9]{6}$ &&
          $ds_out == "$ds_stage/initrd" && ${KERNEL_INSTALL_LAYOUT:-} == other ]]; then
        # kernel-install creates a private directory with mkdtemp; dracut
        # normalizes outfile before calling the modules.
        [[ $1 == "$ds_out" && -d $ds_stage && $(readlink -e -- "$ds_stage") == "$ds_stage" &&
           $(stat -c '%u:%a' -- "$ds_stage") == "$EUID:700" ]] || {
            ds_error 'Expected the canonical output in a private kernel-install directory.'; return 1;
        }
        ds_tmp_output_mount "$ds_out" FSTYPE tmpfs || {
            ds_error 'Kernel-install output must be an ordinary file on the staging tmpfs.'; return 1;
        }
        if [[ -e $ds_out ]]; then
            ds_existing_image_private "$ds_out" || {
                ds_error 'Kernel-install output must be a private root-owned file with a single link.'; return 1;
            }
        elif ! ds_new_image_private "$ds_stage"; then
            ds_error 'Cannot guarantee a private new kernel-install image with the current default ACL.'; return 1
        fi
        return 0
    fi
    ds_error 'Initramfs destination not allowed: use only BOOT, the RAM candidate or tmpfs staging.'
}

ds_init_lock() {
    [[ ! -L $1 && ( ! -e $1 || -f $1 ) ]] || { ds_error 'Invalid maintenance lock file.'; return 1; }
    [[ ! -e $1 ]] || return 0
    # The explicit creation mode also bounds an inherited default ACL.
    /usr/bin/python3 -I - "$1" <<'PY_LOCK'
import os, sys
try:
    fd = os.open(sys.argv[1], os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
except FileExistsError:
    pass
else:
    with os.fdopen(fd, 'wb') as lock:
        lock.write(b'datashur-maint: created private v1\n')
PY_LOCK
}

ds_lock_mode() {
    [[ $(stat -Lc '%u:%a:%h' "/proc/self/fd/$1") == "$EUID:600:1" ]] || {
        ds_error 'Invalid maintenance lock file. For a legacy public lock, stop maintenance, reboot and retry on fresh /run.'
        return 1
    }
}

ds_private_lock() {
    if command cmp -s -- "/proc/self/fd/$1" <(printf '%s\n' 'datashur-maint: created private v1'); then return 0; fi
    # A previous chmod cannot revoke an independent open file description.
    /usr/bin/python3 -I - "$1" <<'PY_LOCK'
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
}

ds_build_lock() {
    # Direct dracut builds must serialize validation and copying with prepare.
    # A CLI/trial build can reuse its inherited open-file description, but an
    # environment variable alone is never evidence that the lock is owned.
    local ds_lock=/run/datashur-maint.lock ds_module_lock_fd
    local ds_inherited=${DS_LOCK_FD:-}
    ds_init_lock "$ds_lock" || return 1
    if [[ $ds_inherited =~ ^[0-9]+$ && /proc/self/fd/$ds_inherited -ef $ds_lock ]]; then
        ds_module_lock_fd=$ds_inherited
    else
        exec {ds_module_lock_fd}>>"$ds_lock" || return 1
    fi
    ds_lock_mode "$ds_module_lock_fd" || return 1
    flock -n "$ds_module_lock_fd" || {
        ds_error 'Another datashur-maint operation is already running.'; return 1;
    }
    ds_private_lock "$ds_module_lock_fd" || return 1
    # Keep the descriptor open throughout the build, including child commands.
    export DS_LOCK_FD=$ds_module_lock_fd
}

# dracut 103 resolves --include paths when it copies, after module_install.
# Keep the existing directory selected by the caller and refuse writes through
# links supplied by a different include or nested in the destination tree.
ds_guard_include_layout() {
    local ds_i ds_target ds_absolute
    local -a ds_pairs=()
    for ds_i in "${!include_target[@]}"; do
        ds_target=${include_target[ds_i]}
        [[ -n ${include_src[ds_i]:-} && -n $ds_target ]] || continue
        IFS= read -r -d '' ds_absolute < <(readlink -mz -- "$initdir/$ds_target") || return 1
        [[ $ds_absolute == "$initdir/"* ]] || {
            ds_error '--include must target a path inside the build tree.'; return 1;
        }
        include_target[ds_i]=/${ds_absolute#"$initdir/"}
        [[ $ds_target != */ ]] || include_target[ds_i]+=/
        ds_pairs+=("${include_src[ds_i]}" "$ds_absolute")
    done
    (( ${#ds_pairs[@]} )) || return 0
    /usr/bin/python3 -I - "${dracutsysrootdir:-}" "${ds_pairs[@]}" <<'PY_INCLUDES'
import os
import sys
from pathlib import Path

def fail(message):
    sys.exit('DATASHUR: --include ' + message)

def walk_error(error):
    raise error

# Each source link is a leaf: dracut copies links as links. Track their write
# locations, including regular-file sources which are themselves symlinks.
links = set()
def check_write(path):
    if path in links or not links.isdisjoint(path.parents):
        fail('would write through a link provided by an include: ' + str(path))

pairs = iter(sys.argv[2:])
for source, target in zip(pairs, pairs):
    src, dest = Path(source), Path(target)
    check_write(dest)
    if not src.is_dir():
        if src.is_symlink():
            links.add(dest)
        continue
    if sys.argv[1] and src.resolve() != Path(sys.argv[1] + source).resolve():
        fail('source and sysroot refer to different directory trees: ' + source)
    for dirname, dirs, files in os.walk(src, onerror=walk_error):
        for name in dirs + files:
            item = Path(dirname) / name
            write = dest / item.relative_to(src)
            check_write(write)
            if write.resolve() != write:
                fail('would write through an existing link inside its destination: ' + str(write))
            if write.is_file() and write.stat().st_nlink > 1:
                fail('would overwrite a multiply linked file: ' + str(write))
            if item.is_symlink():
                links.add(write)
PY_INCLUDES
}

ds_build_guard() {
    local ds_tmp ds_init ds_mount ds_item ds_target ds_protected ds_path
    local ds_staging_kernel=
    [[ ${no_kernel:-} != yes ]] || { ds_error 'A full boot image requires kernel driver installation; disable --no-kernel.'; return 1; }
    [[ ${uefi:-} != yes ]] || { ds_error 'A standalone initramfs is required; disable UEFI image generation.'; return 1; }
    if [[ ${KERNEL_INSTALL_LAYOUT:-} == other && -n ${KERNEL_INSTALL_STAGING_AREA:-} &&
          $outfile == "$KERNEL_INSTALL_STAGING_AREA/initrd" ]]; then
        # 50-dracut.install passes --kernel-image before /boot necessarily
        # contains the kernel. ds_output still checks the exact staging path.
        ds_staging_kernel=${kernel_image:-}
    fi
    ds_host && ds_boot && ds_swap && ds_ram && ds_crypttab && ds_kernel "$kernel" "$ds_staging_kernel" || return 1
    ds_tmp=$(readlink -e -- "$DRACUT_TMPDIR") || return 1
    ds_init=$(readlink -e -- "$initdir") || return 1
    [[ $ds_tmp == "$DS_RAM/tmp/"* && $ds_init == "$ds_tmp/"* ]] || {
        ds_error 'Dracut temporary files must stay in the dedicated RAM workspace.'; return 1;
    }
    ds_mount=$(findmnt -nr -T "$ds_init" -o TARGET) || return 1
    [[ $ds_mount == "$DS_RAM" ]] || { ds_error 'Build directory is outside the dedicated tmpfs.'; return 1; }
    ds_output "$outfile" "$kernel" || return 1
    for ds_item in ${install_items[*]}; do
        [[ $ds_item != /etc/crypttab ]] || {
            ds_error 'install_items would overwrite the image crypttab.'; return 1;
        }
    done
    # Dracut applies --include after modules. Protect both the generated
    # crypttab and the verified header, including overlays of their parents.
    for ds_item in "${include_target[@]}"; do
        ds_target=$(readlink -m -- "$initdir/$ds_item") || return 1
        for ds_protected in etc/crypttab luks/header.img; do
            ds_path=$(readlink -m -- "$initdir/$ds_protected") || return 1
            [[ $ds_target != "$ds_path" && $ds_path != "$ds_target/"* ]] || {
                ds_error "--include target could overwrite image /$ds_protected."; return 1;
            }
        done
    done
    ds_guard_include_layout || return 1
    ds_fresh_header
}
