#!/bin/bash
# Exact existing datashur-maint verification function; no automatic invocation.
verify_image() {
    local ds_k=$1 ds_image="$DS_RAM/prova-$1.img"
    ds_fresh_header
    [[ -f $ds_image && ! -L $ds_image ]] || { ds_error 'Candidata in RAM assente.'; return 1; }
    export TMPDIR="$DS_RAM/tmp"
    lsinitrd -f luks/header.img "$ds_image" > "$DS_RAM/header-verifica.img"
    cmp -s "$DS_RAM/header.img" "$DS_RAM/header-verifica.img" || {
        ds_error 'Header nella candidata diverso dall originale.'; return 1;
    }
    lsinitrd -f etc/crypttab "$ds_image" > "$DS_RAM/crypttab-verifica"
    ds_image_crypttab > "$DS_RAM/crypttab-attesa"
    cmp -s "$DS_RAM/crypttab-attesa" "$DS_RAM/crypttab-verifica" || {
        ds_error 'crypttab della candidata non corretta.'; return 1;
    }
    lsinitrd -m "$ds_image" > "$DS_RAM/moduli-verifica"
    local ds_module
    for ds_module in crypt systemd-cryptsetup i18n qubes-pciback datashur-maint; do
        grep -qx "$ds_module" "$DS_RAM/moduli-verifica" || {
            ds_error "Modulo richiesto assente: $ds_module"; return 1;
        }
    done
}

