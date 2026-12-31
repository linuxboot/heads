#!/bin/bash
# TPM Wrapper - to unify tpm and tpm2 subcommands
#
# NOTE: tpmtotp C code (counter_create.c, unsealfile.c, sealfile2.c, etc.)
# prints ALL output (both success and error messages) via printf() to stdout,
# NOT stderr.  This is a quirk of the tpmtotp toolkit.  When capturing
# output or errors from tpm commands, we must capture stdout (not just stderr).
#
# TPM2 error codes caught by auth-retry grep patterns.
# Reference: TCG TPM2 Part 2 (Structures), Table 18 — TPM_RC (Response Codes)
# https://trustedcomputinggroup.org/resource/tpm-library-specification/
#   0x98e  TPM_RC_AUTH_FAIL       — wrong password, retry allowed
#   0x149  TPM_RC_AUTH_UNAVAILABLE — auth handle wrong for entity (e.g. owner
#           hierarchy auth vs. NV index auth with authwrite attribute)

. /etc/functions.sh

SECRET_DIR="/tmp/secret"
PRIMARY_HANDLE="0x81000000"
ENC_SESSION_FILE="$SECRET_DIR/enc.ctx"
DEC_SESSION_FILE="$SECRET_DIR/dec.ctx"
PRIMARY_HANDLE_FILE="$SECRET_DIR/primary.handle"
TPM2_HOTP_COUNTER_ID=11fe23d

# PCR size in bytes.  Set when we determine what TPM version is in use.
# TPM1 PCRs are always 20 bytes.  TPM2 is allowed to provide multiple PCR banks
# with different algorithms - we always use SHA-256, so they are 32 bytes.
PCR_SIZE=

# Export CONFIG_TPM2_CAPTURE_PCAP=y from your board config to capture tpm2 pcaps to
# /tmp/tpm0.pcap; Wireshark can inspect these.  (This must be enabled at build
# time so the pcap TCTI driver is included.)
if [ "$CONFIG_TPM2_CAPTURE_PCAP" == "y" ]; then
	export TPM2TOOLS_TCTI="pcap:device:/dev/tpmrm0"
	export TCTI_PCAP_FILE="/tmp/tpm0.pcap"
fi

set -e -o pipefail
if [ -r "/tmp/config" ]; then
	. /tmp/config
else
	. /etc/config
fi

# Busybox xxd lacks -r, and we get hex dumps from TPM1 commands.  This converts
# a hex dump to binary data using sed and printf
hex2bin() {
	TRACE_FUNC
	sed 's/\([0-9A-F]\{2\}\)/\\\\\\x\1/gI' | xargs printf
}

# Render a password as 'hex:<hexdump>' for use with tpm2-tools.  Passwords
# should always be passed this way to avoid ambiguity.  (Passing with no prefix
# would choke if the password happened to start with 'file:' or 'hex:'.  Passing
# as a file still chokes if the password begins with 'hex:', oddly tpm2-tools
# accepts 'hex:' in the file content.)
tpm2_password_hex() {
	TRACE_FUNC
	echo "hex:$(echo -n "$1" | xxd -p | tr -d ' \n')"
}

# usage: tpmr.sh pcrread [-a] <index> <file>
# Reads PCR binary data and writes to file.
# -a: Append to file.  Default is to overwrite.
tpm2_pcrread() {
	TRACE_FUNC
	if [ "$1" = "-a" ]; then
		APPEND=y
		shift
	fi

	index="$1"
	file="$2"

	if [ -z "$APPEND" ]; then
		# Don't append - truncate file now so real command always
		# overwrites
		true >"$file"
	fi

	local pcr_tmp rc
	pcr_tmp="$(mktemp /tmp/pcrread.XXXXXX)" || return 1
	rc=0
	DO_WITH_DEBUG tpm2 pcrread -Q -o "$pcr_tmp" "sha256:$index" || rc=$?
	if [ "$rc" -eq 0 ]; then
		cat "$pcr_tmp" >>"$file" || rc=$?
	fi
	rm -f "$pcr_tmp"
	return "$rc"
}
tpm1_pcrread() {
	TRACE_FUNC
	if [ "$1" = "-a" ]; then
		APPEND=y
		shift
	fi

	index="$1"
	file="$2"

	if [ -z "$APPEND" ]; then
		# Don't append - truncate file now so real command always
		# overwrites
		true >"$file"
	fi

	DO_WITH_DEBUG tpm pcrread -ix "$index" | hex2bin >>"$file"
}

# is_hash - Check if a value is a valid hash of a given type
# usage: is_hash <alg> <value>
is_hash() {
	# Must only contain 0-9a-fA-F
	if [ "$(echo -n "$2" | tr -d '0-9a-fA-F' | wc -c)" -ne 0 ]; then return 1; fi
	# SHA-1 hashes are 40 chars
	if [ "$1" = "sha1" ] && [ "${#2}" -eq 40 ]; then return 0; fi
	# SHA-256 hashes are 64 chars
	if [ "$1" = "sha256" ] && [ "${#2}" -eq 64 ]; then return 0; fi
	return 1
}

# extend_pcr_state - extend a PCR state value with more hashes or raw data (which is hashed)
# usage:
# extend_pcr_state <alg> <state> <files/hashes...>
# alg - either 'sha1' or 'sha256' to specify algorithm
# state - a hash value setting the initial state
# files/hashes... - any number of files or hashes, state is extended once for each item
extend_pcr_state() {
	TRACE_FUNC
	local alg="$1"
	local state="$2"
	local next extend
	shift 2

	while [ "$#" -gt 0 ]; do
		next="$1"
		shift
		if is_hash "$alg" "$next"; then
			extend="$next"
		else
			extend="$("${alg}sum" <"$next" | cut -d' ' -f1)"
		fi
		state="$(echo "$state$extend" | hex2bin | "${alg}sum" | cut -d' ' -f1)"
	done
	echo "$state"
}

# There are 3 (and a half) possible formats of event log, each of them requires
# different arguments for grep. Those formats are shown below as heredocs to
# keep all the data, including whitespaces:
# 1) TPM2 log, which can hold multiple hash algorithms at once:
: <<'EOF'
TPM2 log:
	Specification: 2.00
	Platform class: PC Client
TPM2 log entry 1:
	PCR: 2
	Event type: Action
	Digests:
		 SHA256: de73053377e1ae5ba5d2b637a4f5bfaeb410137722f11ef135e7a1be524e3092
		 SHA1: 27c4f1fa214480c8626397a15981ef3a9323717f
	Event data: FMAP: FMAP
EOF
# 2) TPM1.2 log (aka TCPA), digest is always SHA1:
: <<'EOF'
TCPA log:
	Specification: 1.21
	Platform class: PC Client
TCPA log entry 1:
	PCR: 2
	Event type: Action
	Digest: 27c4f1fa214480c8626397a15981ef3a9323717f
	Event data: FMAP: FMAP
EOF
# 3) coreboot-specific format:
#   3.5) older versions printed 'coreboot TCPA log', even though it isn't TCPA
: <<'EOF'
coreboot TPM log:

 PCR-2 27c4f1fa214480c8626397a15981ef3a9323717f SHA1 [FMAP: FMAP]
EOF

# awk script to handle all of the above. Note this gets squashed to one line so
# semicolons are required.
AWK_PROG='
BEGIN {
	getline;
	hash_regex="([a-fA-F0-9]{40,})";
	if ($0 == "TPM2 log:") {
		RS="\n[^[:space:]]";
		pcr="PCR: " pcr;
		alg=toupper(alg) ": " hash_regex;
	} else if ($0 == "TCPA log:") {
		RS="\n[^[:space:]]";
		pcr="PCR: " pcr;
		alg="Digest: " hash_regex;
	} else if ($0 ~ /^coreboot (TCPA|TPM) log:$/) {
		pcr="PCR-" pcr;
		alg=hash_regex " " toupper(alg) " ";
	} else {
		print "Unknown TPM event log format:", $0 > "/dev/stderr";
		exit -1;
	}
}
$0 ~ pcr {
	if (!match($0, alg)) {
		print "Unparsable PCR" pcr " digest line in event log" > "/dev/stderr";
		exit 1;
	}
	print gensub(alg, "\\1", "g", substr($0, RSTART, RLENGTH));
}
'

# usage: replay_pcr <alg> <pcr_num> [ <input_file>|<input_hash> ... ]
# Replays PCR value from CBMEM event log. Note that this contains only the
# measurements performed by firmware, without those performed by Heads (USB
# modules, LUKS header etc). The first argument is the hash algorithm and the
# second is the PCR number, followed by optional
# hashes and/or files extended to given PCR after firmware. Resulting PCR value
# is returned in binary form.  Fails without emitting a digest when the event
# log cannot be read or parsed, so callers cannot mistake the zero digest of an
# empty replay for a collected PCR state.
replay_pcr() {
	TRACE_FUNC
	if [ -z "$2" ]; then
		WARN "No PCR number passed"
		return
	fi
	if [ "$2" -ge 8 ]; then
		WARN "Illegal PCR number ($2)"
		return
	fi
	local log
	if ! log=$(cbmem --tcpa-log); then
		WARN "Unable to read the CBMEM TCPA log; cannot replay PCR$2"
		return 1
	fi
	local alg="$1"
	local pcr="$2"
	local alg_digits=0
	# SHA-1 hashes are 40 chars
	if [ "$alg" = "sha1" ]; then alg_digits=40; fi
	# SHA-256 hashes are 64 chars
	if [ "$alg" = "sha256" ]; then alg_digits=64; fi
	shift 2
	local parsed_log
	if ! parsed_log=$(echo "$log" | awk -v alg="$alg" -v pcr="$pcr" -f <(echo "$AWK_PROG")); then
		WARN "Unable to parse the CBMEM TCPA log; cannot replay PCR$pcr"
		return 1
	fi
	replayed_pcr=$(extend_pcr_state $alg $(printf "%.${alg_digits}d" 0) \
		$parsed_log "$@")
	echo $replayed_pcr | hex2bin
	DEBUG "Replayed cbmem --tcpa-log clean boot state of PCR=$pcr ALG=$alg : $replayed_pcr"
	# To manually introspect current PCR values:
	# PCR-2:
	#     tpmr.sh calcfuturepcr 2 | xxd -p
	# PCR-4, in case of recovery shell (bash used for process substitution):
	#     bash -c "tpmr.sh calcfuturepcr 4 <(echo -n recovery)" | xxd -p
	# PCR-4, in case of normal boot passing through kexec-select-boot.sh:
	#     bash -c "tpmr.sh calcfuturepcr 4 <(echo -n generic)" | xxd -p
	# PCR-5, depending on which modules are loaded for given board:
	#     tpmr.sh calcfuturepcr 5 module0.ko module1.ko module2.ko | xxd -p
	# PCR-6 and PCR-7: similar to 5, but with different files passed
	#  (6: LUKS header, 7: user related cbfs files loaded from cbfs-init)
}

tpm2_extend() {
	TRACE_FUNC
	while true; do
		case "$1" in
		-ix)
			# store index and shift so -ic and -if can be processed
			index="$2"
			shift 2
			;;
		-ic)
			string=$(echo -n "$2")
			hash="$(echo -n "$2" | sha256sum | cut -d' ' -f1)"
			TRACE_FUNC
			DEBUG "TPM: Will extend PCR[$index] with hash of string $string"
			shift 2
			;;
		-if)
			TRACE_FUNC
			DEBUG "TPM: Will extend PCR[$index] with hash of file content $2"
			hash="$(sha256sum "$2" | cut -d' ' -f1)"
			shift 2
			;;
		*)
			break
			;;
		esac
	done
	tpm2 pcrextend "$index:sha256=$hash"
	INFO "TPM: Extended PCR[$index] with hash $hash"
	INFO "TPM: PCR[$index] after extend: $(tpm2 pcrread "sha256:$index" 2>&1 | tail -1)"
}

tpm2_counter_read() {
	TRACE_FUNC
	while true; do
		case "$1" in
		-ix)
			index="$2"
			shift 2
			;;
		*)
			break
			;;
		esac
	done
	local hex_val
	hex_val="$(tpm2 nvread 0x"$index" | xxd -pc8)" || return 1
	echo "$index: $hex_val"
}

# tpm2_counter_inc - Increment a TPM2 counter.
#
# Auth behaviour:
#   -pwdc ""       : try bare nvincrement (index auth — counters created by
#                    nvdefine have empty NV index auth).  On failure, prompt for
#                    owner passphrase and retry with owner auth up to 3 times.
#   -pwdc <pass>   : use owner auth — retry up to 3 times on auth failure,
#                    re-prompting passphrase.
#   (no -pwdc)     : try bare nvincrement first, then prompt and retry as above.
#
# Retry is consistent with tpm2_seal and tpm2_counter_create which also
# re-prompt and retry on authorization failures.
tpm2_counter_inc() {
	TRACE_FUNC
	local index="" pass="" pcrl="" pcrf="" inc_args
	while true; do
		case "$1" in
		-ix) index="$2"; shift 2 ;;
		-pwdc) pass="$2"; shift 2 ;;
		-pcrl) pcrl="$2"; shift 2 ;;
		-pcrf) pcrf="$2"; shift 2 ;;
		*) break ;;
		esac
	done

	inc_args=(nvincrement "0x$index")
	# Prepare PCR policy session if needed (hotp counter)
	if [ -n "$pcrl" ] && [ -n "$pcrf" ]; then
		local policy_session="$SECRET_DIR/counter_inc_policy.session"
		rm -f "$policy_session" 2>/dev/null
		tpm2 startauthsession --policy-session -Q -g sha256 -S "$policy_session"
		at_exit cleanup_session "$policy_session"
		# Check the PCR policy
		tpm2 policypcr -Q -l "sha256:$pcrl" -f "$pcrf" -S "$policy_session"
		inc_args+=(-P "session:$policy_session")
	elif [ -n "$pcrl" ] || [ -n "$pcrf" ]; then
		# enforce passing both or none
		DIE "Inconsistent parameters passed to tpm2_counter_inc for index=0x$index. Please report this bug."
	fi

	# Else try bare nvincrement first (index auth, no owner passphrase needed).
	# This is a pre-check before the owner-auth retry loop and is not
	# counted against the 3-attempt budget below.
	if tpm2 "${inc_args[@]}" 2> >(SINK_LOG "tpm2 nvincrement (index-auth) stderr") > >(SINK_LOG "tpm2 nvincrement (index-auth) stdout"); then
		local hex_val
		hex_val="$(tpm2 nvread 0x$index | xxd -pc8)" || return 1
		echo "$index: $hex_val"
		return 0
	fi
	DEBUG "index-auth nvincrement for 0x$index failed."

	# Retry with owner auth (up to 3 attempts total).
	# If -pwdc was provided, it's cached as tpm_owner_passphrase;
	# otherwise prompt_tpm_owner_password will prompt and cache.
	local attempt=0
	while [ $attempt -lt 3 ]; do
		attempt=$((attempt + 1))
		if [ -z "$pcrl" ] && [ -z "$pcrf" ]; then
			# for policy counters we don't need owner auth. so retry as above
			inc_args=(nvincrement -C o -P "$(tpm2_password_hex "$tpm_owner_passphrase")" "0x$index")
			if [ -n "$pass" ]; then
				tpm_owner_passphrase="$pass"
			else
				prompt_tpm_owner_password
			fi
		fi
		local tmp_err_file=$(mktemp)
		if tpm2 "${inc_args[@]}" 2>"$tmp_err_file" > >(SINK_LOG "tpm2 nvincrement stdout"); then
			rm -f "$tmp_err_file"
			local hex_val
			hex_val="$(tpm2 nvread 0x$index | xxd -pc8)" || return 1
			echo "$index: $hex_val"
			return 0
		fi
		local tmp_err_content="$(cat "$tmp_err_file")"
		rm -f "$tmp_err_file"
		shred -n 10 -z -u /tmp/secret/tpm_owner_passphrase 2>/dev/null || true
		DEBUG "tpm2_counter_inc attempt $attempt failed. Stderr: $tmp_err_content"
		if ! echo "$tmp_err_content" | grep -qiE 'authorization|auth|bad|permission|0x98e|0x149'; then
			DIE "Can't increment TPM counter for $index, access denied."
		fi
		WARN "Authentication failed, retrying..."
	done
	DIE "Can't increment TPM counter for $index after 3 attempts, access denied."
}

# _tpm_auth_retry - Shared retry helper for TPM commands needing owner auth.
#
# Handles both TPM1 (tpmtotp: errors to stdout, uses -pwdo/-pwdc flags)
# and TPM2 (tpm2-tools: errors to stderr, uses -P parameter).
#
# Caching: prompt_tpm_owner_password reuses cached passphrase if available.
# On auth failure the cache is shredded; next prompt will ask the user.
#
# Usage: _tpm_auth_retry <label> <error_stream> <tpm_type> <pw_flag> <cmd...>
#   <label>:        short name for debug (e.g. "counter_create")
#   <error_stream>: "stdout" (TPM1) or "stderr" (TPM2)
#   <tpm_type>:    "tpm1" or "tpm2"
#   <pw_flag>:     passphrase flag for TPM1 (-pwdo or -pwdc), ignored for TPM2
#   <cmd...>:       the tpm command and its non-auth arguments
#
# Exit codes:
#   0: success
#   1: non-auth error (e.g., "out of resources" 0x15) — caller should check
_tpm_auth_retry() {
	local label="$1" error_stream="$2" tpm_type="$3" pw_flag="$4"
	shift 4
	local cmd=("$@")

	local attempt=0
	while [ $attempt -lt 3 ]; do
		attempt=$((attempt + 1))
		prompt_tpm_owner_password
		tpm_owner_passphrase="$(cat /tmp/secret/tpm_owner_passphrase)"

		# Build auth args based on TPM type and flag
		local auth_args=()
		if [ "$tpm_type" = "tpm2" ]; then
			auth_args=(-P "$(tpm2_password_hex "$tpm_owner_passphrase")")
		else
			# TPM1: use the provided flag (-pwdo or -pwdc)
			auth_args=("$pw_flag" "$tpm_owner_passphrase")
		fi

		local tmp_file=$(mktemp)
		local rc=0
		if [ "$error_stream" = "stdout" ]; then
			"${cmd[@]}" "${auth_args[@]}" >"$tmp_file" 2>&1 && rc=0 || rc=$?
		else
			"${cmd[@]}" "${auth_args[@]}" 2>"$tmp_file" >/dev/null && rc=0 || rc=$?
		fi
		if [ $rc -eq 0 ]; then
			DEBUG "_tpm_auth_retry $label: success (attempt $attempt)"
			cat "$tmp_file"
			rm -f "$tmp_file"
			return 0
		fi
		local out_content="$(cat "$tmp_file")"
		DEBUG "_tpm_auth_retry $label attempt $attempt failed: $out_content"
		rm -f "$tmp_file"
		shred -n 10 -z -u /tmp/secret/tpm_owner_passphrase 2>/dev/null || true
		if echo "$out_content" | grep -qiE 'authorization|auth|bad|permission'; then
			WARN "$label failed (bad passphrase?). Retrying..."
		else
			# Non-auth error (e.g., out of resources 0x15)
			echo "$out_content"
			return 1
		fi
	done
	DIE "TPM $label failed after 3 attempts. Please reset the TPM using the GUI menu (Options -> TPM/TOTP/HOTP Options -> Reset the TPM) and try again."
}

# tpm1_counter_create - Create a TPM1 rollback counter.
# Owner passphrase (via _tpm_auth_retry -pwdo) is required for NV_DefineSpace.
# Callers pass -pwdc '' for empty counter auth per TCG spec.
tpm1_counter_create() {
	TRACE_FUNC
	_tpm_auth_retry "counter_create" "stdout" "tpm1" "-pwdo" tpm counter_create "$@"
}

tpm1_counter_delete() {
	TRACE_FUNC
	# should only be called from TPM2. Reset TPM1 instead.
	DIE "TPM1 counter_delete is not implemented"
}

# tpm1_counter_read - Read a TPM1 counter value (no auth needed).
tpm1_counter_read() {
	TRACE_FUNC
	tpm counter_read "$@"
}

# tpm1_counter_increment - Increment a TPM1 rollback counter.
# Args: -ix <index> [ -pwdc <passphrase> ]
#
# Auth behaviour:
#   -pwdc ''       : empty counter auth (SHA1 of ""), correct per TCG spec.
#                    Calls tpm directly without retry — caller handles fallback.
#   -pwdc <pass>   : owner passphrase auth via _tpm_auth_retry (migration).
#   (no -pwdc)     : owner passphrase auth via _tpm_auth_retry (backward compat).
tpm1_counter_increment() {
	TRACE_FUNC
	local counter_id=""
	local pwdc_provided="n"
	local pwdc_value=""
	while [ $# -gt 0 ]; do
		case "$1" in
			-ix) counter_id="$2"; shift 2 ;;
			-pwdc) pwdc_provided="y"; pwdc_value="$2"; shift 2 ;;
			*) shift ;;
		esac
	done
	if [ "$pwdc_provided" = "y" ] && [ -z "$pwdc_value" ]; then
		# Empty counter auth per TCG spec: this is the normal counter
		# increment (no secret). Bypass _tpm_auth_retry because the
		# empty string is intentional, not a user input error.
		# Use || return so set -e doesn't kill the script on DA failure.
		DEBUG "tpm1_counter_increment: empty auth, calling tpm directly"
		tpm counter_increment -ix "$counter_id" -pwdc '' || return $?
	else
		_tpm_auth_retry "counter_increment" "stdout" "tpm1" "-pwdc" \
			tpm counter_increment -ix "$counter_id"
	fi
}

tpm2_counter_create() {
	TRACE_FUNC
	local pass="" label="" index="" pcrl="" pcrf=""
	while [ $# -gt 0 ]; do
		case "$1" in
		-pwdc) pass="$2"; shift 2 ;;
		-la) label="$2"; shift 2 ;;
		-ix) index="$2"; shift 2 ;;
		-pcrl) pcrl="$2"; shift 2 ;;
		-pcrf) pcrf="$2"; shift 2 ;;
		*) break ;;
		esac
	done
	if [ -z "$index" ]; then
		while true; do
			index="1$(dd if=/dev/urandom bs=1 count=3 2>/dev/null | xxd -pc3)"
			[ "$index" != "$TPM2_HOTP_COUNTER_ID" ] && break
		done
	fi

	# create counter with pcr policy (HOTP)
	# or without it (rollback, because firmware changes must not make the rollback counter inaccessible)
	if [ -n "$pcrl" ] && [ -n "$pcrf" ]; then
		local counter_auth_policy
		counter_auth_policy="$SECRET_DIR/counter_auth.policy"
		rm -f "$counter_auth_policy" 2>/dev/null
		tpm2 createpolicy --policy-pcr -l "sha256:$pcrl" -f "$pcrf" -L "$counter_auth_policy" \
			> >(SINK_LOG "tpm2_counter_create createpolicy -ix=$index label=$label") 2>&1
		_tpm_auth_retry "counter_create" "stderr" "tpm2" "-P" \
			tpm2 nvdefine -C o -s 8 -a "ownerread|authread|policywrite|nt=counter" -L "$counter_auth_policy" "0x$index"
	elif [ -z "$pcrl" ] && [ -z "$pcrf" ]; then
		_tpm_auth_retry "counter_create" "stderr" "tpm2" "-P" \
			tpm2 nvdefine -C o -s 8 -a "ownerread|authread|authwrite|nt=counter" "0x$index"
	else
		# pcrl and pcrf must either both be passed or none
		DIE "Inconsistent parameters passed to tpm2_counter_create for index=0x$index. Please report this bug."
	fi

	# On success, output the index for the caller.
	echo "$index: (valid after an increment)"
}

tpm2_counter_delete() {
	TRACE_FUNC
	local pass="" label="" index=""
	while [ $# -gt 0 ]; do
		case "$1" in
		-pwdc) pass="$2"; shift 2 ;;
		-la) label="$2"; shift 2 ;;
		-ix) index="$2"; shift 2 ;;
		*) break ;;
		esac
	done
	if [ -z "$index" ]; then
		return 1
	fi
	# A missing counter on first-run creation is normal, not a failed auth
	# attempt: probe first so the benign case never consumes an auth retry
	# (which would shred the cached owner passphrase and prompt twice).
	if ! tpm2 nvreadpublic "0x$index" >/dev/null 2>&1; then
		DEBUG "no existing counter at 0x$index, nothing to delete"
		return 0
	fi
	# try to delete the counter. we silence all the warnings, because this is just best effort.
	if ! _tpm_auth_retry "counter_delete" "stderr" "tpm2" "-P" \
		tpm2 nvundefine -C o "0x$index" \
		2> >(SINK_LOG "tpmr.sh counter_delete label=$label stderr") \
		> >(SINK_LOG "tpmr.sh counter_delete -ix label=$label stdout"); then
		return 1
	fi
}

tpm2_startsession() {
	TRACE_FUNC
	mkdir -p "$SECRET_DIR"
	tpm2 flushcontext -Q \
		--transient-object ||
		DIE "tpm2_flushcontext: unable to flush transient handles"

	tpm2 flushcontext -Q \
		--loaded-session ||
		DIE "tpm2_flushcontext: unable to flush sessions"

	tpm2 flushcontext -Q \
		--saved-session ||
		DIE "tpm2_flushcontext: unable to flush saved session"
	tpm2 readpublic -Q -c "$PRIMARY_HANDLE" -t "$PRIMARY_HANDLE_FILE" >/dev/null 2>&1
	#TODO: do the right thing to not have to suppress "WARN: check public portion the tpmkey manually" see https://github.com/linuxboot/heads/pull/1630#issuecomment-2075120429
	tpm2 startauthsession -Q -c "$PRIMARY_HANDLE_FILE" --hmac-session -S "$ENC_SESSION_FILE" >/dev/null 2>&1
	#TODO: do the right thing to not have to suppress "WARN: check public portion the tpmkey manually" see https://github.com/linuxboot/heads/pull/1630#issuecomment-2075120429
	tpm2 startauthsession -Q -c "$PRIMARY_HANDLE_FILE" --hmac-session -S "$DEC_SESSION_FILE" >/dev/null 2>&1
	tpm2 sessionconfig -Q --disable-encrypt "$DEC_SESSION_FILE" >/dev/null 2>&1
}

# Use cleanup_session() with at_exit to release a TPM2 session and delete the
# session file.  E.g.:
#   at_exit cleanup_session "$SESSION_FILE"
cleanup_session() {
	TRACE_FUNC
	session_file="$1"
	if [ -f "$session_file" ]; then
		DEBUG "Clean up session: $session_file"
		# Nothing else we can do if this fails, still remove the file
		tpm2 flushcontext -Q "$session_file" || DEBUG "Flush failed for session $session_file"
		rm -f "$session_file"
	else
		DEBUG "No need to clean up session: $session_file"
	fi
}

# Clean up a file by shredding it.  No-op if the file wasn't created.  Use with
# at_exit, e.g.:
#   at_exit cleanup_shred "$FILE"
cleanup_shred() {
	TRACE_FUNC
	shred -n 10 -z -u "$1" 2>/dev/null || true
}

# tpm2_destroy: Destroy a sealed file in the TPM.  The mechanism differs by
# TPM version - TPM2 evicts the file object, so it no longer exists.
tpm2_destroy() {
	TRACE_FUNC
	index="$1" # Index of the sealed file
	size="$2"  # Size of zeroes to overwrite for TPM1 (unused in TPM2)

	# Pad with up to 6 zeros, i.e. '0x81000001', '0x81001234', etc.
	handle="$(printf "0x81%6s" "$index" | tr ' ' 0)"

	# remove possible data occupying this handle
	tpm2 evictcontrol -Q -C p -c "$handle" 2>/dev/null ||
		DIE "Unable to evict secret from TPM NVRAM"
}

# tpm1_destroy: Destroy a sealed file in the TPM.  The mechanism differs by
# TPM version - TPM1 overwrites the file with zeroes, since this can be done
# without authorization.  (Deletion requires authorization.)
tpm1_destroy() {
	TRACE_FUNC
	index="$1" # Index of the sealed file
	size="$2"  # Size of zeroes to overwrite for TPM1

	dd if=/dev/zero bs="$size" count=1 of=/tmp/wipe-totp.sh-zero >/dev/null 2>&1
	tpm nv_writevalue -in "$index" -if /tmp/wipe-totp.sh-zero ||
		DIE "Unable to wipe sealed secret from TPM NVRAM"
}

# tpm2_seal: Seal a file against PCR values and, optionally, a password.
# If a password is given, both the PCRs and password are required to unseal the
# file.  PCRs are provided as a PCR list and data file.  PCR data must be
# provided - TPM2 allows the TPM to fall back to current PCR values, but it is
# not required to support this.
tpm2_seal() {
	TRACE_FUNC
	file="$1" #$KEY_FILE
	index="$2"
	pcrl="$3" #0,1,2,3,4,5,6,7 (does not include algorithm prefix)
	pcrf="$4"
	sealed_size="$5"    # Not used for TPM2
	pass="$6"           # May be empty to seal with no password
	tpm_passphrase="$7" # Owner passphrase - will prompt if needed and not empty
	# TPM Owner Passphrase is always needed for TPM2.

	# bail early if the TPM hasn't been reset and we lack a primary handle.
	if [ ! -f "$PRIMARY_HANDLE_FILE" ]; then
		DIE "Unable to seal secret from TPM; no TPM primary handle. Reset the TPM (Options -> TPM/TOTP/HOTP Options -> Reset the TPM in the GUI) and try again."
	fi
	mkdir -p "$SECRET_DIR"
	bname="$(basename $file)"

	# Pad with up to 6 zeros, i.e. '0x81000001', '0x81001234', etc.
	handle="$(printf "0x81%6s" "$index" | tr ' ' 0)"

	DEBUG "tpm2_seal: file=$file handle=$handle pcrl=$pcrl pcrf=$pcrf pass=$(mask_param "$pass")"

	# Create a policy requiring both PCRs and the object's authentication
	# value using a trial session.
	TRIAL_SESSION="$SECRET_DIR/sealfile_trial.session"
	AUTH_POLICY="$SECRET_DIR/sealfile_auth.policy"
	rm -f "$TRIAL_SESSION" "$AUTH_POLICY"
	tpm2 startauthsession -g sha256 -S "$TRIAL_SESSION"
	# We have to clean up the session
	at_exit cleanup_session "$TRIAL_SESSION"
	# Save the policy hash in case the password policy is not used (we have
	# to get this from the last step, whichever it is).
	tpm2 policypcr -Q -l "sha256:$pcrl" -f "$pcrf" -S "$TRIAL_SESSION" -L "$AUTH_POLICY"
	CREATE_PASS_ARGS=()
	if [ "$pass" ]; then
		# Add an object authorization policy (the object authorization
		# will be the password).  Save the digest, this is the resulting
		# policy.
		tpm2 policyauthvalue -Q -S "$TRIAL_SESSION" -L "$AUTH_POLICY"
		# Pass the password to create later.  Pass the sha256sum of the
		# password to the TPM so the password is not limited to 32 chars
		# in length.
		CREATE_PASS_ARGS=(-p "$(tpm2_password_hex "$pass")")
	fi

	# Create the object with this policy and the auth value.
	# NOTE: We disable USERWITHAUTH and enable ADMINWITHPOLICY so the
	# password cannot be used on its own, the PCRs are also required.
	# (The default is to allow either policy auth _or_ password auth.  In
	# this case the policy includes the password, and we don't want to allow
	# the password on its own.)
	# mask hex of authorization password when supplied (it will be the
	# last parameter if CREATE_PASS_ARGS is non-empty)
	# tpm2 create: -u = public area output, -r = private (encrypted) area output.
	# File extensions match: .pub for the public area, .priv for the private area.
	DO_WITH_DEBUG --mask-position 18 tpm2 create -Q -C "$PRIMARY_HANDLE_FILE" \
		-i "$file" \
		-u "$SECRET_DIR/$bname.pub" \
		-r "$SECRET_DIR/$bname.priv" \
		-L "$AUTH_POLICY" \
		-S "$DEC_SESSION_FILE" \
		-a "fixedtpm|fixedparent|adminwithpolicy" \
		"${CREATE_PASS_ARGS[@]}"

	# tpm2 load: -u = public area input, -r = private (encrypted) area input.
	DO_WITH_DEBUG tpm2 load -Q -C "$PRIMARY_HANDLE_FILE" \
		-u "$SECRET_DIR/$bname.pub" -r "$SECRET_DIR/$bname.priv" \
		-c "$SECRET_DIR/$bname.seal.ctx"

	local attempt=0
	while true; do
		attempt=$((attempt + 1))
		prompt_tpm_owner_password
		tpm_owner_passphrase="$tpm_owner_passphrase"
		tmp_err_file="$(mktemp)"
		tpm2 evictcontrol -Q -C o -P "$(tpm2_password_hex "$tpm_owner_passphrase")" \
			-c "$handle" 2>"$tmp_err_file" || true
		if DO_WITH_DEBUG --mask-position 6 \
			tpm2 evictcontrol -Q -C o -P "$(tpm2_password_hex "$tpm_owner_passphrase")" \
			-c "$SECRET_DIR/$bname.seal.ctx" "$handle" 2>"$tmp_err_file"; then
			rm -f "$tmp_err_file"
			return 0
		fi
		tmp_err_content="$(cat "$tmp_err_file")"
		rm -f "$tmp_err_file"
		DEBUG "Failed attempt $attempt to write sealed secret to NVRAM from tpm2_seal. Stderr: $tmp_err_content"
		shred -n 10 -z -u /tmp/secret/tpm_owner_passphrase 2>/dev/null || true
		if echo "$tmp_err_content" | grep -qiE 'authorization|auth|bad|permission'; then
			if [ "$attempt" -ge 3 ]; then
				DIE "Unable to write sealed secret to TPM NVRAM after 3 attempts. Reset the TPM and try again."
			fi
			WARN "Failed to write sealed secret (bad passphrase?). Retrying..."
		else
			DIE "Unable to write sealed secret to TPM NVRAM. Reset the TPM and try again."
		fi
	done
}
# tpm1_seal - Seal a file to TPM1 NVRAM.
#
# NVRAM Flow:
# 1. Create sealed blob from file + PCR policy (tpm sealfile2)
# 2. Try to write blob to NVRAM index (tpm nv_writevalue)
# 3. If write fails (index doesn't exist), create NVRAM space (tpm nv_definespace)
# 4. Retry write after defining space
#
# Exit code handling:
# - Script uses 'set -e', so we capture TPM exit codes in subshells to avoid
#   premature exit. Some TPM implementations return exit code 2 (index doesn't
#   exist) with empty stderr on first write - we handle this by defining NVRAM.
# - Exit code 0: success
# - Exit code 2: index doesn't exist (normal on first seal after TPM reset)
# - Exit code 3+: other errors (permission denied, bad passphrase, etc.)
#
# PCR policy is set by the caller's pcrl argument; this function adds no
# PCRs. seal-totp.sh seals the TOTP/HOTP shared secret against 0,1,2,3,4,7;
# kexec-seal-key.sh seals the LUKS DUK against 0,1,2,3,4,5,6,7.
tpm1_seal() {
	TRACE_FUNC
	file="$1"
	index="$2"
	pcrl="$3" #0,1,2,3,4,5,6,7 (does not include algorithm prefix)
	pcrf="$4"
	sealed_size="$5"
	pass="$6"                 # May be empty to seal with no password
	tpm_owner_passphrase="$7" # Owner passphrase - will prompt if needed and not empty

	sealed_file="$SECRET_DIR/tpm1_seal_sealed.bin"
	at_exit cleanup_shred "$sealed_file"

	POLICY_ARGS=()

	DEBUG "tpm1_seal arguments: file=$file index=$index pcrl=$pcrl pcrf=$pcrf sealed_size=$sealed_size pass=$(mask_param "$pass") tpm_owner_passphrase=$(mask_param "$tpm_owner_passphrase")"

	# If a passphrase was given, add it to the policy arguments
	if [ "$pass" ]; then
		POLICY_ARGS+=(-pwdd "$pass")
	fi

	# Transform the PCR list and PCR file to discrete arguments
	IFS=',' read -r -a PCR_LIST <<<"$pcrl"
	pcr_file_index=0
	for pcr in "${PCR_LIST[@]}"; do
		# Read each PCR_SIZE block from the file and pass as hex
		POLICY_ARGS+=(-ix "$pcr"
			"$(dd if="$pcrf" skip="$pcr_file_index" bs="$PCR_SIZE" count=1 status=none | xxd -p | tr -d ' ')"
		)
		pcr_file_index=$((pcr_file_index + 1))
	done

	tpm sealfile2 \
		-if "$file" \
		-of "$sealed_file" \
		-hk 40000000 \
		"${POLICY_ARGS[@]}"
	DEBUG "tpm1_seal: sealed blob created at $sealed_file (size=$(wc -c <"$sealed_file" 2>/dev/null || echo 0) bytes), target nv index=$index"

	tmp_out_write="$(mktemp)"
	(
		set +e
		# Capture stdout+stderr: tpmtotp C code prints errors to stdout via printf
		tpm nv_writevalue -in "$index" -if "$sealed_file" >"$tmp_out_write" 2>&1
		echo $? > "$tmp_out_write.exit"
	)
	tpm_result=$(cat "$tmp_out_write.exit")
	tmp_out_content="$(cat "$tmp_out_write")"
	rm -f "$tmp_out_write" "$tmp_out_write.exit"
	DEBUG "tpm1_seal: nv_writevalue result=$tpm_result, output='$tmp_out_content'"

	if [ "$tpm_result" = "0" ]; then
		DEBUG "tpm1_seal: nv_writevalue succeeded"
		return 0
	fi

	# Continue if: exit code is 2 (index doesn't exist) OR output contains "illegal index".
	# Otherwise: unexpected error, die.
	if [ "$tpm_result" != "2" ] && ! echo "$tmp_out_content" | grep -qi 'illegal index'; then
		DEBUG "tpm1_seal nv_writevalue(pre-define) output: $tmp_out_content"
		DEBUG "Failed to write sealed secret to NVRAM from tpm1_seal (unexpected error). Wiping /tmp/secret/tpm_owner_passphrase"
		shred -n 10 -z -u /tmp/secret/tpm_owner_passphrase 2>/dev/null || true
		DIE "Unable to write sealed secret to TPM NVRAM"
	fi
	DEBUG "tpm1_seal: nv index $index is not defined yet (Illegal index); attempting nv_definespace"

	tpm physicalpresence -s ||
		{
			WARN "Unable to assert physical presence"
		}
	# Physical presence only needs to be asserted once — it persists
	# until the TPM is reset.  Asserting it inside the loop would be
	# redundant.

	# NVRAM define+write retry loop: if the passphrase is wrong (e.g. typo),
	# re-prompt and retry up to 3 times, consistent with tpm1_counter_create
	# and tpm2_seal.  This prevents a single mistyped TPM Owner Passphrase
	# from killing the sealing flow.
	local attempt=0
	while [ $attempt -lt 3 ]; do
		attempt=$((attempt + 1))
		prompt_tpm_owner_password
		tpm_owner_passphrase="$(cat /tmp/secret/tpm_owner_passphrase)"
		local tmp_def_out="$(mktemp)"
		if ! DO_WITH_DEBUG --mask-position 7 tpm nv_definespace -in "$index" -sz "$sealed_size" \
			-pwdo "$tpm_owner_passphrase" -per 0 >"$tmp_def_out" 2>&1; then
			local def_out_content="$(cat "$tmp_def_out")"
			rm -f "$tmp_def_out"
			DEBUG "tpm1_seal nv_definespace failed (attempt $attempt): $def_out_content"
			# If auth failure, retry after re-prompt; otherwise bail out.
			if echo "$def_out_content" | grep -qiE 'authorization|auth|bad|permission'; then
				shred -n 10 -z -u /tmp/secret/tpm_owner_passphrase 2>/dev/null || true
				WARN "nv_definespace failed (bad passphrase?). Retrying..."
				continue
			fi
			# Non-auth error (e.g., NVRAM full) — surface it and die.
			shred -n 10 -z -u /tmp/secret/tpm_owner_passphrase 2>/dev/null || true
			DIE "Failed to define NVRAM space for index $index: $def_out_content"
		fi
		rm -f "$tmp_def_out"
		DEBUG "tpm1_seal: nv_definespace succeeded"

		tmp_out_write_after_define="$(mktemp)"
		(
			set +e
			tpm nv_writevalue -in "$index" -if "$sealed_file" >"$tmp_out_write_after_define" 2>&1
			echo $? > "$tmp_out_write_after_define.exit"
		)
		write_result=$(cat "$tmp_out_write_after_define.exit")
		tmp_out_content="$(cat "$tmp_out_write_after_define")"
		rm -f "$tmp_out_write_after_define" "$tmp_out_write_after_define.exit"
		DEBUG "tpm1_seal: nv_writevalue(post-define) attempt $attempt result=$write_result, output='$tmp_out_content'"

		if [ "$write_result" = "0" ]; then
			DEBUG "tpm1_seal: nv_writevalue succeeded after define"
			return 0
		fi
		DEBUG "tpm1_seal nv_writevalue(post-define) output: $tmp_out_content"
		shred -n 10 -z -u /tmp/secret/tpm_owner_passphrase 2>/dev/null || true
		if echo "$tmp_out_content" | grep -qiE 'authorization|auth|bad|permission'; then
			if [ "$attempt" -ge 3 ]; then
				DIE "Unable to write sealed secret to TPM NVRAM after 3 attempts"
			fi
			WARN "Failed to write sealed secret (bad passphrase?). Retrying..."
		else
			DIE "Unable to write sealed secret to TPM NVRAM"
		fi
	done
	DIE "Unable to write sealed secret to TPM NVRAM after 3 attempts"
}

# Unseal a file sealed by tpm2_seal.  The PCR list must be provided, the
# password must be provided if one was used to seal (and cannot be provided if
# no password was used to seal).
tpm2_unseal() {
	TRACE_FUNC
	index="$1"
	pcrl="$2" #0,1,2,3,4,5,6,7 (does not include algorithm prefix)
	sealed_size="$3"
	file="$4"
	pass="$5"

	# TPM2 doesn't care about sealed_size, only TPM1 needs that.  We don't
	# have to separately read the sealed file on TPM2.

	# Pad with up to 6 zeros, i.e. '0x81000001', '0x81001234', etc.
	handle="$(printf "0x81%6s" "$index" | tr ' ' 0)"

	DEBUG "tpm2_unseal: handle=$handle pcrl=$pcrl file=$file pass=$(mask_param "$pass")"

	# If we don't have the primary handle (TPM hasn't been reset), tpm2 will
	# print nonsense error messages about an unexpected handle value.  We
	# can't do anything without a primary handle.
	if [ ! -f "$PRIMARY_HANDLE_FILE" ]; then
		DEBUG "tpm2_unseal: No primary handle, cannot attempt to unseal"
		WARN "No TPM primary handle. Reset the TPM (Options -> TPM/TOTP/HOTP Options -> Reset the TPM in the GUI) before attempting to unseal a secret from TPM NVRAM"
		exit 1
	fi

	POLICY_SESSION="$SECRET_DIR/unsealfile_policy.session"
	rm -f "$POLICY_SESSION"
	tpm2 startauthsession -Q -g sha256 -S "$POLICY_SESSION" --policy-session
	at_exit cleanup_session "$POLICY_SESSION"
	# Check the PCR policy
	tpm2 policypcr -Q -l "sha256:$pcrl" -S "$POLICY_SESSION"
	UNSEAL_PASS_SUFFIX=""

	if [ "$pass" ]; then
		# Add the object authorization policy (the actual password is
		# provided later, but we must include this so the policy we
		# attempt to use is correct).
		tpm2 policyauthvalue -Q -S "$POLICY_SESSION"
		# When unsealing, include the password with the auth session
		UNSEAL_PASS_SUFFIX="+$(tpm2_password_hex "$pass")"
	fi

	# tpm2 unseal will write the unsealed data to stdout and any errors to
	# stderr; capture stderr to log.
	if ! tpm2 unseal -Q -c "$handle" -p "session:$POLICY_SESSION$UNSEAL_PASS_SUFFIX" \
		-S "$ENC_SESSION_FILE" >"$file" 2> >(SINK_LOG "tpm2 stderr"); then
		WARN "Unable to unseal secret from TPM NVRAM"

		# should succeed, exit if it doesn't
		exit 1
	fi
	rm -f "$TMP_ERR_FILE"
}

tpm1_unseal() {
	TRACE_FUNC
	local tmp_err_read
	index="$1"
	pcrl="$2"
	sealed_size="$3"
	file="$4"
	pass="$5"

	# pcrl is unused here because tpm unsealfile (unsealfile.c) does not
	# accept PCR arguments — only tpm sealfile2 (sealfile2.c -ix ...) does.
	# The blob baked at seal time encodes which PCRs were selected and
	# their expected values; TPM_Unseal() enforces PCR matching against
	# current hardware PCRs automatically from the baked digest.

	sealed_file="$SECRET_DIR/tpm1_unseal_sealed.bin"
	at_exit cleanup_shred "$sealed_file"

	rm -f "$sealed_file"

	# Read the sealed blob from NVRAM.  `tpm nv_readvalue` prints a
	# spurious warning about index size that we don't want on the console;
	# capture stderr in the debug log instead.  Password prompts are written
	# directly to the tty and are unaffected by this redirection.
	tmp_err_read="$(mktemp)"
	if ! DO_WITH_DEBUG tpm nv_readvalue \
		-in "$index" \
		-sz "$sealed_size" \
		-of "$sealed_file" \
		2>"$tmp_err_read"; then
		while IFS= read -r line; do
			DEBUG "tpm1_unseal nv_readvalue stderr: $line"
		done <"$tmp_err_read"
		rm -f "$tmp_err_read"
		if [ "$HEADS_NONFATAL_UNSEAL" = "y" ]; then
			DEBUG "nonfatal tpm1_unseal failure: unable to read sealed file from TPM NVRAM"
			return 1
		fi
		DIE "Unable to read sealed file from TPM NVRAM. Use the GUI menu (Options -> TPM/TOTP/HOTP Options -> Generate new TOTP/HOTP secret) to reseal."
	fi
	rm -f "$tmp_err_read"

	PASS_ARGS=()

	if [ -n "$pass" ]; then
		PASS_ARGS=(-pwdd "$pass")
	fi

	# NOTE: tpmtotp C code (unsealfile.c, counter_create.c, etc.) prints
	# ALL output (success and errors) via printf() to stdout, NOT stderr.
	# This is a quirk of the tpmtotp toolkit.  We must capture stdout
	# to detect failure messages like "Error Decryption failure from TPM_Unseal".
	# Also: redirection order matters: >"$file" 2>&1 sends stdout to file, stderr follows.
	# We use a tmp file + variable to avoid set -e killing the function on failure.
	TMP_UNSEAL_OUT=$(mktemp)
	at_exit cleanup_shred "$TMP_UNSEAL_OUT"
	unseal_ok="n"

	if [ -n "$pass" ]; then
		# Run in subshell with set +e to avoid set -e killing the script on failure.
		# Capture stdout (tpmtotp prints errors via printf to stdout, not stderr).
		if ( set +e
			DO_WITH_DEBUG --mask-position 7 tpm unsealfile \
				-if "$sealed_file" \
				-of "$file" \
				"${PASS_ARGS[@]}" \
				-hk 40000000 >"$TMP_UNSEAL_OUT" 2>&1
		); then
			unseal_ok="y"
		fi
	else
		# Run in subshell with set +e to avoid set -e killing the script on failure.
		# Capture stdout (tpmtotp prints errors via printf to stdout, not stderr).
		if ( set +e
			DO_WITH_DEBUG tpm unsealfile \
				-if "$sealed_file" \
				-of "$file" \
				-hk 40000000 >"$TMP_UNSEAL_OUT" 2>&1
		); then
			unseal_ok="y"
		fi
	fi

	if [ "$unseal_ok" = "y" ]; then
		DEBUG "tpm1_unseal: unseal succeeded"
		return 0
	fi
	DEBUG "tpm1_unseal unsealfile output: $(cat "$TMP_UNSEAL_OUT")"
	if [ "$HEADS_NONFATAL_UNSEAL" = "y" ]; then
		DEBUG "nonfatal tpm1_unseal failure: unable to unseal TPM NVRAM blob"
		return 1
	fi
	DIE "Unable to unseal secret from TPM NVRAM. Use the GUI menu (Options -> TPM/TOTP/HOTP Options -> Generate new TOTP/HOTP secret) to reseal."
}

# cache_owner_passphrase <passphrase>
# Store the TPM owner passphrase in SECRET_DIR for the current boot session.
# The original callers wrote the passphrase to a file directly; the helper
# provides identical behaviour and keeps the code DRY.
cache_owner_password() {
	TRACE_FUNC
	mkdir -p "$SECRET_DIR"
	DEBUG "Caching TPM Owner Passphrase to $SECRET_DIR/tpm_owner_passphrase"
	printf '%s' "$1" >"$SECRET_DIR/tpm_owner_passphrase"
}

# Reset a TPM2 device for Heads.  (Previous versions in origin/master put the
# comment about caching directly in this function, which is preserved below.)
tpm2_reset() {
	TRACE_FUNC
	tpm_owner_passphrase="$1"
	# output TPM Owner Passphrase to a file to be reused in this boot session until recovery shell/reboot
	# (using cache_owner_password() to avoid duplicating the write logic)
	cache_owner_password "$tpm_owner_passphrase"

    # 1. Request that TPM2_Clear be allowed by clearing the disableClear flag
    #    via the platform hierarchy.  Some TPMs (e.g. Google CR50) do not
    #    implement ClearControl; continue regardless since those TPMs typically
    #    do not have disableClear set.  If disableClear is actually set, the
    #    following TPM2_Clear will report the error.
	if ! DO_WITH_DEBUG tpm2 clearcontrol -C platform c >/dev/null 2>&1; then
		LOG "tpm2_reset: unable to clear disableClear; attempting TPM2_Clear anyway"
	fi

	# 2. Factory-style clear via platform hierarchy.
	#    This destroys all previous owner/endorsement/lockout auth and user-created objects.
	if ! DO_WITH_DEBUG tpm2 clear -c platform >/dev/null 2>&1; then
		LOG "tpm2_reset: TPM2_Clear via platform hierarchy failed; TPM not reset"
		return 1
	fi

	# 3. Re-own the TPM for Heads: set new owner and endorsement auth.
	# don't echo the owner passphrase in debug logs
	# hide the owner auth hex (argument index 4)
	if ! DO_WITH_DEBUG --mask-position 4 tpm2 changeauth -c owner "$(tpm2_password_hex "$tpm_owner_passphrase")" >/dev/null 2>&1; then
		LOG "tpm2_reset: unable to set owner auth"
		return 1
	fi

	# mask endorsement passphrase too (argument index 4)
	if ! DO_WITH_DEBUG --mask-position 4 tpm2 changeauth -c endorsement "$(tpm2_password_hex "$tpm_owner_passphrase")" >/dev/null 2>&1; then
		LOG "tpm2_reset: unable to set endorsement auth"
		return 1
	fi

	# 4. Create and persist Heads primary key.
	# hide owner passphrase during primary creation (argument index 11)
	if ! DO_WITH_DEBUG --mask-position 11 tpm2 createprimary -C owner -g sha256 -G "${CONFIG_PRIMARY_KEY_TYPE:-rsa}" \
		-c "$SECRET_DIR/primary.ctx" \
		-P "$(tpm2_password_hex "$tpm_owner_passphrase")" >/dev/null 2>&1; then
		LOG "tpm2_reset: unable to create primary"
		return 1
	fi

	# and hide passphrase when evicting the primary handle (argument index 8)
	if ! DO_WITH_DEBUG --mask-position 8 tpm2 evictcontrol -C owner -c "$SECRET_DIR/primary.ctx" "$PRIMARY_HANDLE" \
		-P "$(tpm2_password_hex "$tpm_owner_passphrase")" >/dev/null 2>&1; then
		LOG "tpm2_reset: unable to persist primary"
		shred -u "$SECRET_DIR/primary.ctx" >/dev/null 2>&1
		return 1
	fi

	shred -u "$SECRET_DIR/primary.ctx" >/dev/null 2>&1

	DO_WITH_DEBUG tpm2_startsession >/dev/null 2>&1

	# Set the dictionary attack parameters.  TPM2 defaults vary widely, we
	# want consistent behavior on any TPM.
	# * --max-tries=10: Allow 10 failures before lockout.  This allows the
	#   user to quickly "burst" 10 failures without significantly impacting
	#   the rate allowed for a dictionary attacker.
	#   Most TPM2 flows ask for the TPM Owner Passphrase 2-4 times, so this allows
	#   a handful of mistypes and some headroom for an expected unseal
	#   failure if firmware is updated.
	#   Remember that an auth failure is also counted any time an unclean
	#   shutdown occurs (see TPM2 spec part 1, section 19.8.6, "Non-orderly
	#   Shutdown").
	# * --recovery-time=3600: Forget an auth failure every 1 hour.
	# * --lockout-recovery-time: After a failed lockout recovery auth, the
	#   TPM must be reset to try again.
	#
	# Heads does not offer a way to reset dictionary attack lockout, instead
	# the TPM can be reset and new secrets sealed.
	tpm2 dictionarylockout -Q --setup-parameters \
		--max-tries=10 \
		--recovery-time=3600 \
		--lockout-recovery-time=0 \
		--auth="session:$ENC_SESSION_FILE" >/dev/null 2>&1 ||
		LOG "tpm2_reset: unable to set dictionary lockout parameters"

	# 6. Set a random DA lockout password so DA reset requires another TPM reset.
	# The default lockout password is empty, so we must set this, and we
	# don't need to provide any auth (use the default empty password).
	tpm2 changeauth -Q -c lockout \
		"hex:$(dd if=/dev/urandom bs=32 count=1 status=none 2>/dev/null | xxd -p | tr -d ' \n')" \
		>/dev/null 2>&1 || LOG "tpm2_reset: unable to set lockout password"
}

tpm1_reset() {
	TRACE_FUNC
	tpm_owner_passphrase="$1"
	# output tpm_owner_passphrase to a file to be reused in this boot session until recovery shell/reboot
	# (using cache_owner_password() under the hood)
	cache_owner_password "$tpm_owner_passphrase"

	# 1. Request physical presence and enable TPM.
	DO_WITH_DEBUG tpm physicalpresence -s >/dev/null 2>&1 || LOG "tpm1_reset: unable to set physical presence"
	DO_WITH_DEBUG tpm physicalenable >/dev/null 2>&1 || LOG "tpm1_reset: unable to physicalenable"

	# Ensure TPM is not deactivated.
	DO_WITH_DEBUG tpm physicalsetdeactivated -c >/dev/null 2>&1 || LOG "tpm1_reset: unable to clear deactivated state"

	# 2. Force clear: this is the critical full reset for TPM 1.2.
	if ! DO_WITH_DEBUG tpm forceclear >/dev/null 2>&1; then
		LOG "tpm1_reset: tpm forceclear failed; TPM not reset (firmware policy or state blocking clear)"
		return 1
	fi

	# Re-enable after clear (some platforms require this).
	DO_WITH_DEBUG tpm physicalenable >/dev/null 2>&1 || LOG "tpm1_reset: unable to physicalenable after clear"

	# 3. Take ownership with the new TPM owner passphrase.
	if ! DO_WITH_DEBUG --mask-position 3 tpm takeown -pwdo "$tpm_owner_passphrase" >/dev/null 2>&1; then
		LOG "tpm1_reset: tpm takeown failed after forceclear"
		return 1
	fi

	# 4. Leave TPM enabled, present, and not deactivated.
	DO_WITH_DEBUG tpm physicalpresence -s >/dev/null 2>&1 || LOG "tpm1_reset: unable to set physical presence (final)"
	DO_WITH_DEBUG tpm physicalenable >/dev/null 2>&1 || LOG "tpm1_reset: unable to physicalenable (final)"
	DO_WITH_DEBUG tpm physicalsetdeactivated -c >/dev/null 2>&1 || LOG "tpm1_reset: unable to clear deactivated state (final)"
}

# Perform final cleanup before boot and lock the platform hierarchy.
tpm2_kexec_finalize() {
	TRACE_FUNC

	# Flush sessions and transient objects
	tpm2 flushcontext -Q --transient-object ||
		WARN "tpm2_flushcontext: unable to flush transient handles"
	tpm2 flushcontext -Q --loaded-session ||
		WARN "tpm2_flushcontext: unable to flush sessions"
	tpm2 flushcontext -Q --saved-session ||
		WARN "tpm2_flushcontext: unable to flush saved session"

	# Add a random passphrase to platform hierarchy to prevent TPM2 from
	# being cleared in the OS.
	# This passphrase is only effective before the next boot.
	INFO "TPM: Locking TPM2 platform hierarchy"
	randpass=$(dd if=/dev/urandom bs=4 count=1 status=none 2>/dev/null | xxd -p)
	tpm2 changeauth -c platform "$randpass" ||
		WARN "Failed to lock platform hierarchy of TPM2"
}

tpm2_shutdown() {
	TRACE_FUNC

	# Prepare for shutdown.
	# This is a "clear" shutdown (do not preserve runtime state) since we
	# are not going to resume later, we are powering off (or rebooting).
	tpm2 shutdown -Q --clear
}

if [ "$CONFIG_TPM" != "y" ]; then
	DIE "No TPM!"
fi

# TPM1 - most commands forward directly to tpm, but some are still wrapped for
# consistency with tpm2.
if [ "$CONFIG_TPM2_TOOLS" != "y" ]; then
	PCR_SIZE=20 # TPM1 PCRs are always SHA-1
	subcmd="$1"
	# Don't shift yet, for most commands we will just forward to tpm.
	case "$subcmd" in
	pcrread)
		shift
		tpm1_pcrread "$@"
		;;
	pcrsize)
		echo "$PCR_SIZE"
		;;
	calcfuturepcr)
		shift
		replay_pcr "sha1" "$@"
		;;
	counter_read)
		shift
		tpm1_counter_read "$@"
		;;
	counter_increment)
		shift
		tpm1_counter_increment "$@"
		;;
	counter_create)
		shift
		tpm1_counter_create "$@"
		;;
counter_delete)
	tpm1_counter_delete "$@"
	;;
	destroy)
		shift
		tpm1_destroy "$@"
		;;
	extend)
		# Check if we extend with a hash or a file
		if [ "$4" = "-if" ]; then
			hash="$(sha1sum "$5" | cut -d' ' -f1)"
			INFO "TPM: Extending PCR[$3] with content of $5 (hash: $hash)"
		elif [ "$4" = "-ic" ]; then
			string=$(echo -n "$5")
			hash="$(echo -n "$5" | sha1sum | cut -d' ' -f1)"
			INFO "TPM: Extending PCR[$3] with content of string '$5' (hash: $hash)"
		fi

		TRACE_FUNC
		# Silence stdout/stderr, they're only useful for debugging
		# and DO_WITH_DEBUG captures them
		DO_WITH_DEBUG exec tpm "$@" &>/dev/null

		# Read PCR value after extend (TPM1 uses SHA1, read from sysfs)
		pcr_value=$(grep -i "PCR-0*$3:" /sys/class/tpm/tpm0/pcrs | head -1 | cut -d: -f2 | tr -d ' ')
		INFO "TPM: PCR[$3] after extend: $pcr_value"
		INFO "TPM: Extended PCR[$3] with hash $hash"
		;;
	seal)
		shift
		tpm1_seal "$@"
		;;
	startsession) ;; # Nothing on TPM1.
	unseal)
		shift
		tpm1_unseal "$@"
		;;
	reset)
		shift
		INFO "TPM: Resetting TPM"
		tpm1_reset "$@"
		STATUS_OK "TPM reset completed"
		;;
	kexec_finalize) ;; # Nothing on TPM1.
	shutdown) ;;       # Nothing on TPM1.
	*)
		# Keep passthrough raw here: callers decide whether to wrap with
		# DO_WITH_DEBUG (and --mask-position when passing secrets).
		DEBUG "Direct translation from tpmr.sh to tpm1 call"
		exec tpm "$@"
		;;
	esac
	# Exit with the status of the dispatched command so TPM1 callers can
	# react to failures, matching the TPM2 path, which already propagates
	# it. Branches that are no-ops on TPM1 still exit zero, since a
	# matched empty case body returns zero.
	exit $?
fi

# TPM2 - all commands implemented as wrappers around tpm2
PCR_SIZE=32 # We use the SHA-256 PCRs
subcmd="$1"
shift 1
case "$subcmd" in
pcrread)
	tpm2_pcrread "$@"
	;;
pcrsize)
	echo "$PCR_SIZE"
	;;
calcfuturepcr)
	replay_pcr "sha256" "$@"
	;;
	extend)
	TRACE_FUNC
	# Show INFO message with what's being extended for auditability
	# -ic: extend with string, -if: extend with file content
	if [ "$3" = "-ic" ]; then
		# -ic: the string is passed directly
		hash="$(echo -n "$4" | sha256sum | cut -d' ' -f1)"
		INFO "TPM: Extending PCR[$2] with content of string '$4' (hash: $hash)"
	else
		# -if: the file content is used
		hash="$(sha256sum "$4" | cut -d' ' -f1)"
		INFO "TPM: Extending PCR[$2] with content of $4 (hash: $hash)"
	fi
	tpm2_extend "$@"
	;;
counter_read)
	tpm2_counter_read "$@"
	;;
counter_increment)
	tpm2_counter_inc "$@"
	;;
counter_create)
	tpm2_counter_create "$@"
	;;
counter_delete)
	tpm2_counter_delete "$@"
	;;
destroy)
	tpm2_destroy "$@"
	;;
seal)
	tpm2_seal "$@"
	;;
startsession)
	tpm2_startsession "$@"
	;;
unseal)
	tpm2_unseal "$@"
	;;
reset)
	INFO "TPM: Resetting TPM"
	tpm2_reset "$@"
	STATUS_OK "TPM reset completed"
	;;
kexec_finalize)
	tpm2_kexec_finalize "$@"
	;;
shutdown)
	tpm2_shutdown "$@"
	;;
*)
	DIE "Command $subcmd not wrapped!"
	;;
esac
