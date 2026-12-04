#!/bin/bash
# Build-time module only: none of this code runs during boot.
check() { return 0; }
depends() { echo 'crypt systemd-cryptsetup i18n qubes-pciback'; }
install() {
    . /usr/local/lib/datashur-maint/common.sh || exit 1
    ulimit -c 0 || exit 1
    ds_build_guard || exit 1
    inst_dir /luks || exit 1
    inst_dir /etc || exit 1
    cp -- "$DS_RAM/header.img" "$initdir/luks/header.img" || exit 1
    chmod 600 "$initdir/luks/header.img" || exit 1
    ds_image_crypttab > "$initdir/etc/crypttab" || exit 1
    chmod 600 "$initdir/etc/crypttab" || exit 1
}
