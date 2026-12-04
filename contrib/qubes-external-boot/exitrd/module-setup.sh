#!/bin/bash
# Independent addon: the existing datashur-maint module remains unchanged.
# Optional until the tested integration is explicitly enabled. Installing this
# directory alone must not change unrelated kernel updates during the trial.
check() { return 255; }
depends() { echo 'datashur-maint'; return 0; }
v56_exitrd_fatal() {
    dfatal 'V56 exitrd: incomplete shutdown payload; image build aborted.'
    # dracut103 does not act on module_install's return status. Returning 1
    # would allow a seemingly successful candidate without the new component.
    exit 1
}
install() {
    local work
    . /usr/local/lib/datashur-maint/common.sh || v56_exitrd_fatal
    ds_build_guard || v56_exitrd_fatal
    work=$(mktemp -d "$DS_RAM/tmp/v56-exitrd.XXXXXX") || v56_exitrd_fatal
    # The builder creates a separate generic environment, never a copy of this
    # initdir (which contains the detached LUKS header).
    /usr/bin/python3 -I /usr/local/lib/v56-exitrd/payload-builder.py build \
        --work "$work" --output "$work/payload.cpio" \
        --manifest "$work/metadata.json" --kernel "$kernel" || v56_exitrd_fatal
    inst_dir /usr/lib/v56-exitrd || v56_exitrd_fatal
    inst_simple "$work/payload.cpio" /usr/lib/v56-exitrd/payload.cpio || v56_exitrd_fatal
    inst_simple "$work/metadata.json" /usr/lib/v56-exitrd/metadata.json || v56_exitrd_fatal
    (cd "$work" && sha256sum payload.cpio) > "$initdir/usr/lib/v56-exitrd/payload.sha256" || v56_exitrd_fatal
    inst_multiple bash cpio sha256sum mount umount mountpoint findmnt \
        mkdir rmdir mktemp chroot cat cp || v56_exitrd_fatal
    inst_hook pre-pivot 98 "$moddir/stage-exitrd.sh" || v56_exitrd_fatal
    # Clean build products are retained in the maintenance tmpfs for inspection
    # and disappear on datashur-maint finish. No persistent copy is created here.
}
