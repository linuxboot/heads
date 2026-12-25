#!/bin/bash
# Generate a random secret, seal it with the PCRs
# and write it to the TPM NVRAM.
#
# Pass in a hostname if you want to change it from the default string
#

. /etc/functions.sh

TRACE_FUNC

TPM_NVRAM_SPACE=4d47

HOST="$1"
if [ -z "$HOST" ]; then
	HOST="TPMTOTP"
fi

TOTP_SECRET="/tmp/secret/totp.key"
TOTP_SEALED="/tmp/secret/totp.sealed"

STATUS "Generating TOTP secret"
dd \
	if=/dev/urandom \
	of="$TOTP_SECRET" \
	count=1 \
	bs=20 \
	2>/dev/null ||
	DIE "Unable to generate 20 random bytes"

secret="$(base32 <$TOTP_SECRET)"

INFO "TPM: Reading PCR values for TOTP sealing policy"
PCR_FILE="/tmp/secret/pcrf.bin"
if ! read_totp_pcr "$PCR_FILE"; then
	rm -f "$PCR_FILE" 2>/dev/null
	DIE "Unable to read TPM PCR values; the TOTP secret was not sealed. Reset the TPM (Options -> TPM/TOTP/HOTP Options -> Reset the TPM in the GUI) and try again."
fi
# tpmr.sh seal prompts for the owner passphrase and caches it under
# /tmp/secret; the cache is shredded only after a failed attempt.

# if the board has TPM2 tools, check for the primary handle before
# attempting to seal; a missing handle is the most common reason for
# failure and we want to give the same message as unseal-totp.sh.
if [ "$CONFIG_TPM2_TOOLS" = "y" ] && [ ! -f "/tmp/secret/primary.handle" ]; then
	DIE "Unable to seal TOTP secret; no TPM primary handle. Reset the TPM (Options -> TPM/TOTP/HOTP Options -> Reset the TPM in the GUI) then generate a new TOTP secret."
fi

# perform sealing via tpmr.sh. Failures may indicate missing primary handle
# or other TPM state issues. Avoid DO_WITH_DEBUG so interactive prompts
# (TPM owner passphrase on TPM1) are not hidden from the user.
STATUS "Sealing TOTP secret to TPM NVRAM"
if ! tpmr.sh seal "$TOTP_SECRET" "$TPM_NVRAM_SPACE" 0,1,2,3,4,7 "$PCR_FILE" 312 ""; then
	# tpmr.sh already logged details; guide user generically to reset TPM
	DIE "Unable to seal TOTP secret to TPM NVRAM; reset the TPM (Options -> TPM/TOTP/HOTP Options -> Reset the TPM in the GUI) and try again."
fi
STATUS_OK "TOTP secret sealed to TPM successfully"
#Make sure we clear TPM TOTP sealed if we succeed to seal TOTP
shred -n 10 -z -u "$TOTP_SEALED" 2>/dev/null
rm -f "$PCR_FILE" 2>/dev/null

url="otpauth://totp/$HOST?secret=$secret"

DEBUG "TOTP secret output on screen (both URL and QR code)"
qrenc "$url"

# NOTE() would also write the secret to /tmp/debug.log. Show it on the
# console only (NOTE's /dev/console pattern, without the log write) and
# log the display event, not the value: debug logs are routinely shared
# for troubleshooting and must never contain secret material.
echo >/dev/console 2>/dev/null
echo -e "\033[3;37mNOTE:\033[0m TOTP secret for manual input (device without camera): $secret" >/dev/console 2>/dev/null
echo >/dev/console 2>/dev/null
sleep 3
DEBUG "TOTP secret displayed on console for manual input (value not logged)"
secret=""
url=""
