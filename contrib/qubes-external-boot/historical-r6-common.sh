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

ds_boot() {
    local ds_uuid ds_fs ds_opts
    read -r ds_uuid ds_fs ds_opts < <(findmnt -nr -M /boot -o UUID,FSTYPE,OPTIONS)
    [[ $ds_uuid == "$DS_BOOT_UUID" && $ds_fs == ext4 && ,$ds_opts, == *,rw,* ]] || {
        ds_error '/boot must be the expected datAshur filesystem, mounted read/write.'; return 1;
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
    read -r ds_target ds_fs ds_opts < <(findmnt -nr -M "$DS_RAM" -o TARGET,FSTYPE,OPTIONS)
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
    [[ $1 =~ ^[a-zA-Z0-9][a-zA-Z0-9._+-]*$ ]] || { ds_error 'Invalid kernel version.'; return 1; }
    [[ -s /boot/vmlinuz-$1 && ! -L /boot/vmlinuz-$1 && -d /lib/modules/$1 ]] || {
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

ds_output() {
    local ds_out ds_stage ds_fs
    ds_out=$(readlink -m -- "$1") || return 1
    case "$ds_out" in
        "/boot/initramfs-$2.img" | "$DS_RAM/prova-$2.img") return 0 ;;
    esac
    ds_stage=${KERNEL_INSTALL_STAGING_AREA:-}
    if [[ $ds_stage =~ ^/tmp/kernel-install\.staging\.[a-zA-Z0-9]{6}$ &&
          $ds_out == "$ds_stage/initrd" && ${KERNEL_INSTALL_LAYOUT:-} == other ]]; then
        [[ $(readlink -e -- "$ds_stage") == "$ds_stage" ]] || return 1
        ds_fs=$(findmnt -nr -T "$ds_stage" -o FSTYPE) || return 1
        [[ $ds_fs == tmpfs ]] && return 0
    fi
    ds_error 'Initramfs destination not allowed: use only BOOT, the RAM candidate or tmpfs staging.'
}

ds_build_guard() {
    local ds_tmp ds_init ds_mount ds_item
    ds_host && ds_boot && ds_swap && ds_ram && ds_crypttab && ds_kernel "$kernel" || return 1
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
    ds_fresh_header
}
