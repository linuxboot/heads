#!/bin/bash
# Build-time module only: none of this code runs during boot.
check() { return 0; }
depends() { echo 'crypt systemd-cryptsetup i18n qubes-pciback'; }
installkernel() {
    if [[ ${kernel_only:-} == yes ]]; then
        dfatal 'datashur-maint requires a full initramfs build to include the LUKS header.'
        return 1
    fi
}
install() {
    . /usr/local/lib/datashur-maint/common.sh || exit 1
    ulimit -c 0 || exit 1
    ds_build_lock || exit 1
    ds_build_guard || exit 1
    # Both the regular candidate and the isolated trial place their output on this mount.
    local destination
    destination=$(readlink -m -- "$outfile") || exit 1
    if [[ $destination == "$DS_RAM/"* ]]; then
        if [[ -e $destination ]]; then
            ds_existing_image_private "$destination" || {
                ds_error 'The RAM output must be a private root-owned file with a single link.'; exit 1;
            }
        elif ! ds_new_image_private "${destination%/*}"; then
            ds_error 'Cannot guarantee a private new RAM image with the current default ACL.'; exit 1
        fi
    fi
    inst_dir /luks || exit 1
    inst_dir /etc || exit 1
    cp -- "$DS_RAM/header.img" "$initdir/luks/header.img" || exit 1
    chmod 600 "$initdir/luks/header.img" || exit 1
    ds_image_crypttab > "$initdir/etc/crypttab" || exit 1
    chmod 600 "$initdir/etc/crypttab" || exit 1
}
