#! /bin/bash
set -e -o pipefail

. /etc/functions.sh

TRACE_FUNC
# Unpack a Linux initramfs archive.
#
# In general, the initramfs archive is one or more cpio archives, optionally
# compressed, concatenated together.  Uncompressed and compressed segments can
# exist in the same file.  Zero bytes between segments are skipped.  To properly
# unpack such an archive, all segments must be unpacked.
#
# This script unpacks such an archive, but with a limitation that once a
# compressed segment is reached, no more segments can be read.  This works for
# common initrds on x86, where the microcode must be stored in an initial
# uncompressed segment, followed by the "real" initramfs content which is
# usually in one compressed segment.
#
# The limitation comes from gunzip/unzstd, there's no way to prevent them from
# consuming trailing data or tell us the member/frame length.  The script
# succeeds with whatever was extracted, since this is used to extract particular
# files and boot can proceed as long as those files were found.
#
# Real call sites / use cases:
# - kexec-iso-init.sh: unpack ISO initramfs to inspect or extract boot content
#   from untrusted boot media.
# - kexec-save-default.sh (save_key path, TPM DUK/disk unlock key default boot
#   setup): unpack selected /boot initrd to read crypttab entries and prepare
#   kexec key injection overrides.
# - inject_firmware.sh: unpack initrd to inject firmware blobs.

INITRAMFS_ARCHIVE="$1"
DEST_DIR="$2"
shift
shift
# Remaining positional parameters "$@" go to cpio as optional filename patterns.

CPIO_SAFE_FLAG=""
if cpio --help 2>&1 | grep -q -- '--no-absolute-filenames'; then
	CPIO_SAFE_FLAG="--no-absolute-filenames"
fi

# Detect '..' path components in newc/crc (070701/070702) cpio member names.
# Walks cpio records by header fields (namesize/filesize) and validates only
# member names, so file contents cannot trigger false positives.  Returns 0
# (unsafe) when a traversal component is found, 1 when clean.  Reads the full
# stream so callers do not see SIGPIPE under pipefail.
# Returns: 0 = traversal found, 1 = clean, 2 = scanner error.
cpio_stream_has_dotdot() {
	local _pf=0 _ps
	set -o | grep -qE '^pipefail[[:space:]]+on' && _pf=1
	set +o pipefail
	hexdump -v -e '16/1 "%02x " "\n"' 2>/dev/null | awk '
	function hd(h,   i,c,v,cl) {
		v=0; h=tolower(h)
		for (i=1; i<=length(h); i++) {
			c=substr(h,i,1)
			cl=index("0123456789abcdef",c)-1
			if (cl<0) cl=0
			v=v*16+cl
		}
		return v
	}
	function od2a(h,  i,out) {
		out=""
		for (i=1; i<=length(h); i+=2) out=out sprintf("%c", hd(substr(h,i,2)))
		return out
	}
	function hdfield(h,   s,i,c) {
		s=od2a(h)
		if (length(s)!=8) { err=1; return 0 }
		s=tolower(s)
		for (i=1; i<=8; i++) {
			c=substr(s,i,1)
			if (index("0123456789abcdef",c)==0) { err=1; return 0 }
		}
		return hd(s)
	}
	function al4(n) { if (n%4==0) return 0; return 4-(n%4) }
	BEGIN { st="HDR"; need=110; got=0; hdr=""; namehex=""; namenul=0; bad=0; err=0 }
	{
		line=$0
		gsub(/^[ \t]+/,"",line)
		n=split(line,a,/ +/)
		for (i=1; i<=n; i++) {
			b=a[i]
			if (b=="") continue
			if (st=="HDR") {
				if (got==0 && b=="00") continue
				hdr=hdr b; got++
				if (got==need) {
					magic=substr(hdr,1,12)
					if (magic!="303730373031" && magic!="303730373032") { st="DRAIN"; continue }
					namesize=hdfield(substr(hdr,189,16))
					filesize=hdfield(substr(hdr,109,16))
					mode=hdfield(substr(hdr,29,16))
					# BusyBox cpio masks symlink target sizes to 13 bits.
					if (int(mode/4096)%16==10) filesize=filesize%8192
					if (err) { st="DRAIN"; continue }
					if (namesize > 8191) { bad=1; st="DRAIN"; continue }
					namehex=""; namenul=0; got=0; need=namesize; st="NAME"
					if (need==0) { st="NPAD"; need=al4(110); got=0 }
				}
			} else if (st=="NAME") {
				got++
				if (b!="00" && !namenul) namehex=namehex b
				if (b=="00") namenul=1
				if (got==need) {
					lh=length(namehex)
					if (lh % 2 == 0) {
						trav=0
						if (namehex=="2e2e" || substr(namehex,1,6)=="2e2e2f" || (lh>=6 && substr(namehex,lh-5)=="2f2e2e")) trav=1
						else for (p=1; p+7<=lh; p+=2) if (substr(namehex,p,8)=="2f2e2e2f") { trav=1; break }
						if (trav) bad=1
					}
					if (tolower(namehex)=="545241494c4552212121") { st="HDR"; need=110; got=0; hdr=""; namehex=""; namenul=0; continue }
					np=al4(110+namesize); got=0; need=np; st="NPAD"
					if (need==0) { got=0; need=filesize+al4(filesize); st="DATA"; if (need==0) { st="HDR"; need=110; got=0; hdr=""; namehex=""; namenul=0 } }
				}
			} else if (st=="NPAD") {
				got++
				if (got==need) { got=0; need=filesize+al4(filesize); st="DATA"; if (need==0) { st="HDR"; need=110; got=0; hdr=""; namehex=""; namenul=0 } }
			} else if (st=="DATA") {
				remain = need - got
				avail = n - i + 1
				if (avail >= remain) {
					i += remain - 1
					st="HDR"; need=110; got=0; hdr=""; namehex=""; namenul=0
				} else {
					got += avail
					next
				}
			} else if (st=="DRAIN") {
				# consume remaining bytes to avoid SIGPIPE
				next
			}
		}
	}
	END { exit (err ? 2 : (bad ? 0 : 1)) }
	'
	_ps=("${PIPESTATUS[@]}")
	[ "$_pf" -eq 1 ] && set -o pipefail
	if [ "${_ps[0]:-2}" -ne 0 ]; then
		return 2
	fi
	case "${_ps[1]:-2}" in
	0) return 0 ;;
	1) return 1 ;;
	*) return 2 ;;
	esac
}

# Consume zero bytes, the first nonzero byte read (if any) is repeated on stdout
consume_zeros() {
	TRACE_FUNC
	next_byte='00'
	while [ "$next_byte" = "00" ]; do
		# if we reach EOF, next_byte becomes empty (dd does not fail)
		next_byte="$(dd bs=1 count=1 status=none | tohex_plain)"
	done
	# if we finished due to nonzero byte (not EOF), then carry that byte
	if [ -n "$next_byte" ]; then
		echo -n "$next_byte" | xxd -p -r
	fi
}

_zstd_run() {
	local _in="$1" _out="$2"
	if command -v zstd-decompress >/dev/null 2>&1; then
		zstd-decompress -d <"$_in" >"$_out" 2>/dev/null
	else
		zstd -d -q <"$_in" >"$_out" 2>/dev/null
	fi
}

# Decompress the first complete zstd frame, ignoring any trailing data or
# zero padding.  The frame boundary is derived from its headers (including
# the optional checksum), so trailing bytes cannot make a valid frame fail
# and payload bytes are never mistaken for padding.  Corrupt or truncated
# frames are still rejected.
_zstd_decompress_to() {
	local _in="$1" _out="$2"
	local _pf=0 _ps _len _tmp _rc
	# Common case: no trailing data, so no frame parsing is necessary.
	if _zstd_run "$_in" "$_out"; then
		return 0
	fi
	set -o | grep -qE '^pipefail[[:space:]]+on' && _pf=1
	set +o pipefail
	_hexfile="$(mktemp /tmp/unpack_initramfs_hex_XXXXXX 2>/dev/null)" || _hexfile="/tmp/unpack_initramfs_hex_$$"
	hexdump -v -e '16/1 "%02x " "\n"' "$_in" >"$_hexfile" 2>/dev/null
	_hex_rc=$?
	_len="$(awk '
	function hv(h,   i,c,v,cl) {
		v=0; h=tolower(h)
		for (i=1; i<=length(h); i++) {
			c=substr(h,i,1)
			cl=index("0123456789abcdef",c)-1
			if (cl<0) cl=0
			v=v*16+cl
		}
		return v
	}
	BEGIN {
		st="MAGIC"; magicgot=0; pos=0; bad=0; done=0
		fcs_flag=0; single=0; checksum=0; dict_flag=0; chkgot=0
		optneed=0; optgot=0
		bhgot=0; bhval=0
		data_remain=0
	}
	{
		line=$0
		gsub(/^[ \t]+/,"",line)
		n=split(line,a,/ +/)
		for (i=1; i<=n; i++) {
			b=a[i]
			if (b=="") continue
			if (done || bad) { next }
			if (st=="MAGIC") {
				magic[magicgot]=b; magicgot++; pos++
				if (magicgot==4) {
					if (magic[0]!="28" || magic[1]!="b5" || magic[2]!="2f" || magic[3]!="fd") { bad=1 }
					else st="FHD"
				}
			} else if (st=="FHD") {
				fhd=hv(b); pos++
				fcs_flag=int(fhd/64)%4
				single=int(fhd/32)%2
				checksum=int(fhd/4)%2
				dict_flag=fhd%4
				wlen = (single==0) ? 1 : 0
				dlen = (dict_flag==0)?0:(dict_flag==1?1:(dict_flag==2?2:4))
				if (single==1) {
					if (fcs_flag==0) flen=1
					else if (fcs_flag==1) flen=2
					else if (fcs_flag==2) flen=4
					else flen=8
				} else {
					if (fcs_flag==0) flen=0
					else if (fcs_flag==1) flen=2
					else if (fcs_flag==2) flen=4
					else flen=8
				}
				optneed = wlen + dlen + flen
				optgot = 0
				if (optneed==0) { st="BLOCKHDR" }
				else { st="OPTFIELDS" }
			} else if (st=="OPTFIELDS") {
				pos++; optgot++
				if (optgot>=optneed) { st="BLOCKHDR" }
			} else if (st=="BLOCKHDR") {
				if (bhgot==0) { bhval=hv(b); bhgot=1; pos++ }
				else if (bhgot==1) { bhval=bhval + hv(b)*256; bhgot=2; pos++ }
				else { bhval=bhval + hv(b)*65536; bhgot=3; pos++
					block_last = bhval % 2
					block_type = int(bhval/2) % 4
					block_size = int(bhval/8)
					bhgot=0; bhval=0
					if (block_type==3) { bad=1 }
					else {
						if (block_type==1) data_remain=1
						else data_remain=block_size
						if (data_remain==0) {
							if (block_last==1) {
								if (checksum==1) { st="CHECKSUM"; chkgot=0 }
								else { done=1; st="TRAIL" }
							} else {
								st="BLOCKHDR"
							}
						} else {
							st="BLOCKDATA"
						}
					}
				}
			} else if (st=="BLOCKDATA") {
				pos++; data_remain--
				if (data_remain<=0) {
					if (block_last==1) {
						if (checksum==1) { st="CHECKSUM"; chkgot=0 }
						else { done=1; st="TRAIL" }
					} else {
						st="BLOCKHDR"
					}
				}
			} else if (st=="CHECKSUM") {
				pos++; chkgot++
				if (chkgot>=4) { done=1; st="TRAIL" }
			} else if (st=="TRAIL") {
			}
		}
	}
	END {
		if (bad || !done) exit 1
		print pos
	}
	' "$_hexfile" 2>/dev/null)"
	_awk_rc=$?
	rm -f "$_hexfile"
	[ "$_pf" -eq 1 ] && set -o pipefail
	if [ "$_hex_rc" -ne 0 ] || [ "$_awk_rc" -ne 0 ] || [ -z "$_len" ]; then
		return 1
	fi
	case "$_len" in
		''|*[!0-9]*) return 1 ;;
	esac
	if [ "$_len" -le 0 ]; then
		return 1
	fi
	_tmp="$(mktemp /tmp/unpack_initramfs_zstd_in_XXXXXX 2>/dev/null)" || _tmp="/tmp/unpack_initramfs_zstd_in_$$"
	head -c "$_len" "$_in" >"$_tmp" 2>/dev/null
	_zstd_run "$_tmp" "$_out"
	_rc=$?
	rm -f "$_tmp"
	return $_rc
}


unpack_cpio() {
	(
		cd "$dest_dir"
		# GNU cpio exits non-zero when trailing data follows the TRAILER entry
		# in a concatenated multi-segment archive.  BusyBox cpio ignores it.
		# Accept either exit code  --  extraction was successful either way.
		if [ -n "$CPIO_SAFE_FLAG" ]; then
			cpio -i -d "$CPIO_SAFE_FLAG" "$@" 2>/dev/null || true
		else
			cpio -i -d "$@" 2>/dev/null || true
		fi
	)
}

# unpack the first segment of an archive, then write the rest to another file
unpack_first_segment() {
	TRACE_FUNC
	unpack_archive="$1"
	dest_dir="$2"
	rest_archive="$3"
	shift 3

	mkdir -p "$dest_dir"

	_zstd_tmp=""

	# peek the beginning of the file to determine what type of content is next
	magic="$(dd if="$unpack_archive" bs=6 count=1 status=none 2>/dev/null | tohex_plain)"

	# When using BusyBox cpio (no --no-absolute-filenames flag), scan raw cpio
	# headers before extracting so untrusted ISO initramfs archives with '..'
	# entries cannot traverse out of $dest_dir into the Heads rootfs.
	if [ -z "$CPIO_SAFE_FLAG" ]; then
		case "$magic" in
		303730373031* | 303730373032*)
			_scan_rc=0
			cpio_stream_has_dotdot <"$unpack_archive" || _scan_rc=$?
			if [ "$_scan_rc" -eq 0 ]; then
				DIE "Refusing initramfs archive with '..' path traversal"
			elif [ "$_scan_rc" -ne 1 ]; then
				WARN "Failed to scan initramfs archive for '..' path traversal (scanner rc=$_scan_rc)"
				DEBUG "Refusing extraction: cannot verify initramfs is free of '..' traversal"
				return 1
			fi
			;;
		1f8b* | 1f9e*)
			set +o pipefail
			if gunzip <"$unpack_archive" 2>/dev/null | cpio_stream_has_dotdot; then
				_ps=("${PIPESTATUS[@]}")
			else
				_ps=("${PIPESTATUS[@]}")
			fi
			set -o pipefail
			if [ "${_ps[0]:-1}" -ne 0 ]; then
				WARN "Failed to decompress initramfs archive for traversal scan (gunzip rc=${_ps[0]:-1})"
				DEBUG "Refusing extraction: cannot verify compressed initramfs is free of '..' traversal"
				return 1
			fi
			_scan_rc="${_ps[1]:-2}"
			if [ "$_scan_rc" -eq 0 ]; then
				DIE "Refusing initramfs archive with '..' path traversal"
			elif [ "$_scan_rc" -ne 1 ]; then
				WARN "Failed to scan decompressed initramfs archive for '..' path traversal (scanner rc=$_scan_rc)"
				DEBUG "Refusing extraction: cannot verify compressed initramfs is free of '..' traversal"
				return 1
			fi
			;;
		fd37*)
			set +o pipefail
			if unxz <"$unpack_archive" 2>/dev/null | cpio_stream_has_dotdot; then
				_ps=("${PIPESTATUS[@]}")
			else
				_ps=("${PIPESTATUS[@]}")
			fi
			set -o pipefail
			if [ "${_ps[0]:-1}" -ne 0 ]; then
				WARN "Failed to decompress initramfs archive for traversal scan (unxz rc=${_ps[0]:-1})"
				DEBUG "Refusing extraction: cannot verify compressed initramfs is free of '..' traversal"
				return 1
			fi
			_scan_rc="${_ps[1]:-2}"
			if [ "$_scan_rc" -eq 0 ]; then
				DIE "Refusing initramfs archive with '..' path traversal"
			elif [ "$_scan_rc" -ne 1 ]; then
				WARN "Failed to scan decompressed initramfs archive for '..' path traversal (scanner rc=$_scan_rc)"
				DEBUG "Refusing extraction: cannot verify compressed initramfs is free of '..' traversal"
				return 1
			fi
			;;
		28b5*)
			_zstd_tmp="$(mktemp /tmp/unpack_initramfs_zstd_XXXXXX 2>/dev/null)" || _zstd_tmp="/tmp/unpack_initramfs_zstd_$$"
			if ! _zstd_decompress_to "$unpack_archive" "$_zstd_tmp"; then
				WARN "Failed to decompress initramfs archive for traversal scan (zstd)"
				DEBUG "Refusing extraction: cannot verify compressed initramfs is free of '..' traversal"
				rm -f "$_zstd_tmp"
				return 1
			fi
			_scan_rc=0
			cpio_stream_has_dotdot <"$_zstd_tmp" || _scan_rc=$?
			if [ "$_scan_rc" -eq 0 ]; then
				DIE "Refusing initramfs archive with '..' path traversal"
			elif [ "$_scan_rc" -ne 1 ]; then
				WARN "Failed to scan decompressed initramfs archive for '..' path traversal (scanner rc=$_scan_rc)"
				DEBUG "Refusing extraction: cannot verify compressed initramfs is free of '..' traversal"
				rm -f "$_zstd_tmp"
				return 1
			fi
			;;
		esac
	fi

	# For zstd, decompress once into a temporary file before extraction so
	# the traversal scan (above) and extraction share one decoded output.
	# Accept legal trailing zero padding while rejecting corrupt input.
	case "$magic" in
	28b5*)
		if [ -z "$_zstd_tmp" ] || [ ! -f "$_zstd_tmp" ]; then
			_zstd_tmp="$(mktemp /tmp/unpack_initramfs_zstd_XXXXXX 2>/dev/null)" || _zstd_tmp="/tmp/unpack_initramfs_zstd_$$"
			if ! _zstd_decompress_to "$unpack_archive" "$_zstd_tmp"; then
				WARN "Failed to decompress initramfs archive for extraction (zstd)"
				DEBUG "Refusing extraction: cannot decompress zstd initramfs archive"
				rm -f "$_zstd_tmp"
				return 1
			fi
		fi
		;;
	esac

	# read this segment of the archive, then write the rest to the next file
	(
		case "$magic" in
		00*)
			DEBUG "archive segment $magic: uncompressed cpio"
			consume_zeros
			cat
			;;
		303730373031* | 303730373032*) # plain cpio
			DEBUG "archive segment $magic: plain cpio"
			# BusyBox cpio stops at the first TRAILER; GNU cpio reads past
			# it and consumes subsequent segments.  Find the TRAILER offset
			# so we can limit cpio's input to exactly one segment.
			_trailer_off=$(strings -t d "$unpack_archive" 2>/dev/null | \
				grep -F 'TRAILER!!!' | head -1 | awk '{print $1}') || true
			if [ -n "$_trailer_off" ]; then
				# In new-format cpio the entire header is ASCII hex digits,
				# so `strings` sees one continuous printable string from the
				# entry header through the filename.  _trailer_off points to
				# the START of the TRAILER entry header (not the filename).
				# TRAILER namesize is always 11 ("TRAILER!!!\0") and filesize
				# is 0.  Entry size = ROUNDUP(110 + 11, 4) = 124 bytes.
				_seg_end=$((_trailer_off + 124))
				dd bs="$_seg_end" count=1 status=none 2>/dev/null | unpack_cpio "$@" || true
				cat || true
			else
				unpack_cpio "$@"
				cat || true
			fi
			;;
		1f8b* | 1f9e*) # gzip
			DEBUG "archive segment $magic: gzip"
			gunzip | unpack_cpio "$@"
			;;
		fd37*) # xz
			DEBUG "archive segment $magic: xz"
			unxz | unpack_cpio "$@"
			;;
		28b5*) # zstd
			DEBUG "archive segment $magic: zstd"
			unpack_cpio "$@" <"$_zstd_tmp"
			rm -f "$_zstd_tmp"
			_zstd_tmp=""
			;;
		*) # unknown
			DIE "Can't decompress initramfs archive, unknown type: $magic"
			# The following are magic values for other compression formats
			#  but not added because not tested.
			# TODO: open an issue for unsupported magic number reported on DIE.
			# 
			#425a*) # bzip2
			#	DEBUG "archive segment $magic: bzip2"
			#	bunzip2 | unpack_cpio
			#;;
			#5d00*) # lzma
			#	DEBUG "archive segment $magic: lzma"
			#	unlzma | unpack_cpio
			#;;
			#894c*) # lzo
			#	DEBUG "archive segment $magic: lzo"
			#	lzop -d | unpack_cpio
			#;;
			#0221*) # lz4
			#	DEBUG "archive segment $magic: lz4"
			#	lz4 -d | unpack_cpio
			#	;;
			;;
		esac
	) <"$unpack_archive" >"$rest_archive"

	orig_size="$(stat -c %s "$unpack_archive")"
	rest_size="$(stat -c %s "$rest_archive")"
	DEBUG "archive segment $magic: $((orig_size - rest_size)) bytes"
}

DEBUG "Unpacking $INITRAMFS_ARCHIVE to $DEST_DIR"

next_archive="$INITRAMFS_ARCHIVE"
# Temp files for intermediate segments.  Using mktemp avoids collision when
# multiple unpacker instances run in parallel (e.g. test harness).
# The cleanup trap removes these when the script exits.
rest_archive="$(mktemp /tmp/unpack_initramfs_rest_XXXXXX 2>/dev/null)" || rest_archive="/tmp/unpack_initramfs_rest_$$"
next_segment="$(mktemp /tmp/unpack_initramfs_next_XXXXXX 2>/dev/null)" || next_segment="/tmp/unpack_initramfs_next_$$"
trap 'rm -f "$rest_archive" "$next_segment" "${_zstd_tmp:-}"' EXIT

# Break when there is no remaining data
while [ -s "$next_archive" ]; do
	unpack_first_segment "$next_archive" "$DEST_DIR" "$rest_archive" "$@"
	mv "$rest_archive" "$next_segment"
	# next_archive and next_segment point to the same file after the mv;
	# keep them in sync so both reference the correct current segment.
	next_archive="$next_segment"
	# GNU cpio reads past the first TRAILER and consumes all cpio entries
	# across concatenated segments, leaving only residual bytes.  BusyBox
	# cpio stops at the first TRAILER.  If only a few bytes remain (< min
	# cpio header = 110 bytes), we're done.
	rest_size="$(stat -c %s "$next_archive" 2>/dev/null || echo 0)"
	[ "$rest_size" -lt 110 ] && break
done
