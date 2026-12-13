#!/bin/bash
# Verify a controlled trial output or the normal maintenance candidate.
verify_image() (
    set -o pipefail
    local ds_image="${2:-$DS_RAM/prova-$1.img}"
    local ds_actual ds_expected ds_magic
    ds_fresh_header || return
    [[ -f $ds_image && ! -L $ds_image ]] || { ds_error 'RAM candidate image is missing.'; return 1; }
    # lsinitrd extracts an embedded initramfs before reading individual members.
    ds_magic=$(od -An -tx1 -N6 -- "$ds_image") || return
    ds_magic=${ds_magic//[[:space:]]/}
    [[ $ds_magic != 4d5a* ]] || { ds_error 'Expected a standalone initramfs, found a UEFI image.'; return 1; }
    # dracut 103 dispatches raw CRC (070702) to xzcat. Enable pass-through
    # only for this exact main archive, after an optional early newc (070701).
    unset XZ_DEFAULTS XZ_OPT || return
    if [[ $ds_magic == 303730373031 && -x /usr/lib/dracut/skipcpio ]]; then
        # Drain the probe once so pipefail preserves genuine skipcpio errors.
        ds_magic=$(/usr/lib/dracut/skipcpio "$ds_image" | { od -An -tx1 -N6 && cat >/dev/null; }) || return
        ds_magic=${ds_magic//[[:space:]]/}
    fi
    if [[ $ds_magic == 303730373032 ]]; then export XZ_DEFAULTS=--force; fi
    # Keep extraction under the verified mount, including with older common.sh.
    export TMPDIR="$DS_RAM"
    lsinitrd -f luks/header.img "$ds_image" | cmp -s "$DS_RAM/header.img" - || {
        ds_error 'Cannot verify the candidate header against the original.'; return 1;
    }
    ds_actual=$(lsinitrd -f etc/crypttab "$ds_image" | sha256sum) || return
    ds_expected=$(ds_image_crypttab | sha256sum) || return
    [[ $ds_actual == "$ds_expected" ]] || {
        ds_error 'The candidate crypttab is incorrect.'; return 1;
    }
    lsinitrd -f usr/lib/dracut/modules.txt "$ds_image" | awk '
        BEGIN {
            n = split("crypt systemd-cryptsetup i18n qubes-pciback datashur-maint", modules)
            for (i = 1; i <= n; i++) missing[modules[i]] = 1
        }
        { delete missing[$0] }
        END {
            for (module in missing) {
                print "DATASHUR: Required module missing: " module
                exit 1
            }
        }' >&2
)
