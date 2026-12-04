# Need to set CB_OUTPUT_FILE before board .config included so
# that target overrides in x230/x430-flash (eg) are properly handled
GIT_HASH	:= $(shell git rev-parse HEAD)
GIT_STATUS	:= $(shell \
	if git diff --exit-code >/dev/null ; then \
		echo clean ; \
	else \
		echo dirty ; \
	fi)
HEADS_GIT_VERSION	:= $(shell git describe --abbrev=7 --tags --dirty)
GIT_TIMESTAMP		:= $(shell git log -1 --format=%cd --date=format:'%Y%m%d%H%M')
# Release builds: HEAD is exactly on a tag AND working tree is clean.
# Dev builds: any untagged commit, commits ahead of a tag, or dirty tree.
# Dev filenames include a compact timestamp for chronological sorting;
# the git describe suffix (v0.2.1-N-gHASH) provides the commit hash for
# exact traceability without the branch name.
GIT_IS_RELEASE		:= $(shell git describe --exact-match --tags HEAD >/dev/null 2>&1 \
				&& git diff --exit-code >/dev/null 2>&1 \
				&& echo y || echo n)
ifeq ($(GIT_IS_RELEASE),y)
GIT_VERSION_SUFFIX	:= $(HEADS_GIT_VERSION)
else
GIT_VERSION_SUFFIX	:= $(GIT_TIMESTAMP)-$(HEADS_GIT_VERSION)
endif

# Override BRAND_NAME to set the name displayed in the UI, filenames, versions, etc.
BRAND_NAME	?= Heads

all:
-include .config

modules-y 	:=
pwd 		:= $(shell pwd)
config		:= $(pwd)/config
# These are dynamic, must not expand right here
build		= $(pwd)/build/$(CONFIG_TARGET_ARCH)
packages 	= $(pwd)/packages/$(CONFIG_TARGET_ARCH)
INSTALL		= $(pwd)/install/$(CONFIG_TARGET_ARCH)
log_dir		= $(build)/log
board_build	= $(build)/$(BOARD)


# Estimated memory required per job in GB (e.g., 1GB for gcc)
MEM_PER_JOB_GB ?= 1

# Controls how many parallel jobs are invoked in subshells
CPUS            ?= $(shell nproc)
AVAILABLE_MEM_GB   ?= $(shell cat /proc/meminfo | grep MemAvailable | awk '{print int($$2 / 1024)}')

# Calculate the maximum number of jobs based on available memory
MAX_JOBS_MEM := $(shell echo $$(( $(AVAILABLE_MEM_GB) / $(MEM_PER_JOB_GB) )))

# Use the minimum of the system's CPUs and the calculated max jobs based on memory
CPUS            := $(shell echo $$(($(CPUS) < $(MAX_JOBS_MEM) ? $(CPUS) : $(MAX_JOBS_MEM))))

# Load average can be adjusted to be higher than CPUS to allow for some CPU overcommit
# Multiply by 3 and then divide by 2 to achieve the effect of multiplying by 1.5 using integer arithmetic
LOADAVG         ?= $(shell echo $$(( ($(CPUS) * 3) / 2 )))

# Construct MAKE_JOBS with dynamic CPU count and load average
MAKE_JOBS       := -j$(CPUS) --load-average=$(LOADAVG) # Add other flags as needed to be more adaptive to CIs

# Print out the settings and compare system values with actual ones used
$(info ----------------------------------------------------------------------)
$(info !!!!!! BUILD SYSTEM INFO !!!!!!)
$(info System CPUS: $(shell nproc))
$(info System Available Memory: $(AVAILABLE_MEM_GB) GB)
$(info System Load Average: $(shell uptime | awk '{print $$10}'))
$(info ----------------------------------------------------------------------)
$(info Used **CPUS**: $(CPUS))
$(info Used **LOADAVG**: $(LOADAVG))
$(info Used **AVAILABLE_MEM_GB**: $(AVAILABLE_MEM_GB) GB)
$(info ----------------------------------------------------------------------)
$(info **MAKE_JOBS**: $(MAKE_JOBS))
$(info )
$(info Variables available for override (use 'make VAR_NAME=value'):)
$(info **CPUS** (default: number of processors, e.g., 'make CPUS=4'))
$(info **LOADAVG** (default: 1.5 times CPUS, e.g., 'make LOADAVG=54'))
$(info **AVAILABLE_MEM_GB** (default: memory available on the system in GB, e.g., 'make AVAILABLE_MEM_GB=4'))
$(info **MEM_PER_JOB_GB** (default: 1GB per job, e.g., 'make MEM_PER_JOB_GB=2'))
$(info ----------------------------------------------------------------------)
ifeq "$(V)" ""
$(info Hint: If the build fails, re-run with V=1 for full configure + validation output)
$(info Verbose example: ./docker_repro.sh make BOARD=$(BOARD) V=1)
$(info ----------------------------------------------------------------------)
endif
$(info !!!!!! Build starts !!!!!!)
$(if $(BOARD),$(info COMMIT $(GIT_HASH) $(HEADS_GIT_VERSION)),)


# Build metadata timestamps are derived from the current commit rather than
# the wall clock, so hashes.txt/sizes.txt headers, the measurement log lines,
# and the update ZIP are deterministic for a given commit.  Fall back to
# SOURCE_DATE_EPOCH, then epoch 0, when the tree has no commit (source tarball).
COMMIT_EPOCH := $(shell git log -1 --format=%ct 2>/dev/null || echo $${SOURCE_DATE_EPOCH:-0})
# Timestamps should be in ISO format
DATE := $(shell date -u -d "@$(COMMIT_EPOCH)" --rfc-3339=seconds)

BOARD		?= qemu-coreboot-fbwhiptail-tpm1

# Use unmaintained_boards if the board config lives there, else boards.
ifneq "y" "$(shell [ -r '$(pwd)/unmaintained_boards/$(BOARD)/$(BOARD).config' ] && echo y)"
CONFIG		:= $(pwd)/boards/$(BOARD)/$(BOARD).config
else
CONFIG		:= $(pwd)/unmaintained_boards/$(BOARD)/$(BOARD).config
endif

ifneq "y" "$(shell [ -r '$(CONFIG)' ] && echo y)"
$(error $(CONFIG): board configuration does not exist)
endif

# By default, we are building for x86, up to a board to change this variable
CONFIG_TARGET_ARCH := x86

# Modules must be rebuilt when the build inputs that affect their binaries
# change. Otherwise a reused tree can stage a binary compiled with another
# board's toolchain/config into the initrd, and the same commit then produces
# different hashes.txt and update ZIP bytes. The stamp is rewritten in place
# only when its content changes, so Make uses it as a reliable prerequisite.
build_env_inputs := $(wildcard Makefile modules/* $(CONFIG) docker/DOCKER_REPRO_DIGEST flake.nix flake.lock)
build_env_sig := $(shell { cat $(build_env_inputs) 2>/dev/null; \
	printf '%s\n' '$(HEADS_BUILD_IMAGE)'; \
} | sha256sum | cut -d' ' -f1)
build_env_stamp = $(build)/build-env.sha256

# musl-cross-make's shared cross compiler depends only on compiler-affecting
# inputs, not board config or unrelated modules/*, so switching boards of the
# same architecture or editing an unrelated module does not invalidate it.
musl_build_env_inputs := $(wildcard Makefile modules/musl-cross-make docker/DOCKER_REPRO_DIGEST flake.nix flake.lock)
musl_build_env_sig := $(shell { cat $(musl_build_env_inputs) 2>/dev/null; printf '%s\n' '$(HEADS_BUILD_IMAGE)'; } | sha256sum | cut -d' ' -f1)
musl_build_env_stamp = $(build)/musl-build-env.sha256

# Legacy flash boards have to be handled specifically for some functionality
# (e.g. they don't generate upgrade packages, lack bash, etc.)  Use this to
# guard behavior that is specific to legacy flash boards only.  Don't use it for
# behavior that might be needed for other boards, use specific configs instead.
CONFIG_LEGACY_FLASH := n

include $(CONFIG)

# Include site-local/config only if it exists, downstreams can set configs for
# all boards, including overriding values specified by boards.  site-local is
# not a part of the upstream distribution but is for downstreams to insert
# customizations at well-defined points, like in coreboot:
# https://doc.coreboot.org/tutorial/managing_local_additions.html
-include $(pwd)/site-local/config

CB_OUTPUT_BASENAME	:= $(shell echo $(BRAND_NAME) | tr A-Z a-z)-$(BOARD)-$(GIT_VERSION_SUFFIX)
CB_OUTPUT_FILE		:= $(CB_OUTPUT_BASENAME).rom
CB_OUTPUT_FILE_GPG_INJ	:= $(CB_OUTPUT_BASENAME)-gpg-injected.rom
CB_BOOTBLOCK_FILE	:= $(CB_OUTPUT_BASENAME).bootblock
CB_UPDATE_PKG_FILE	:= $(CB_OUTPUT_BASENAME).zip
LB_OUTPUT_FILE		:= linuxboot-$(BOARD)-$(GIT_VERSION_SUFFIX).rom

# Unless otherwise specified, we are building for heads
CONFIG_HEADS	?= y

# Unless otherwise specified, we are building bash to have non-interactive shell for scripts (arrays and bashisms)
CONFIG_BASH	?= y

# Unless otherwise specified, we build kbd to have setfont, loadkeys and keymaps
CONFIG_KBD	?= y
#loadkeys permits to load .map source files directly
CONFIG_KBD_LOADKEYS ?= y


# USB keyboards can be ignored, optionally supported, or required.
#
# To optionally support USB keyboards, export CONFIG_SUPPORT_USB_KEYBOARD=y.  To
# default the setting to 'on', also export CONFIG_USER_USB_KEYBOARD=y.
#
# To require USB keyboard support (not user-configurable, for boards with no
# built-in keyboard), export CONFIG_USB_KEYBOARD_REQUIRED=y.
ifeq "$(CONFIG_USB_KEYBOARD_REQUIRED)" "y"
# CONFIG_USB_KEYBOARD_REQUIRED implies CONFIG_SUPPORT_USB_KEYBOARD.
export CONFIG_SUPPORT_USB_KEYBOARD=y
endif

# Determine arch part for a host triplet
ifeq "$(CONFIG_TARGET_ARCH)" "x86"
MUSL_ARCH := x86_64
else ifeq "$(CONFIG_TARGET_ARCH)" "ppc64"
MUSL_ARCH := powerpc64le
else
$(error "Unexpected value of $$(CONFIG_TARGET_ARCH): $(CONFIG_TARGET_ARCH)")
endif

# Initrd BCJ: an optional instruction-set filter requiring a matching kernel
# decoder.  The filter is gated only by CONFIG_TARGET_ARCH=x86; maintained x86
# coreboot configs enable CONFIG_XZ_DEC_X86, while legacy LinuxBoot is an exception.
# Non-x86 uses plain LZMA2.  CONFIG_RD_XZ is needed only where the kernel unpacks
# an external initrd; the built-in initramfs stream needs CONFIG_XZ_DEC.  On Talos
# the build host decompresses initrd.cpio.xz to raw cpio, which is embedded in
# zImage.bundled, so the guest never decodes that stream; the guest instead
# decodes the kernel's own built-in initramfs XZ stream, which also has no BCJ.
# For ppc64 this is also the only useful choice: xz's PowerPC BCJ matches
# big-endian PowerPC branch encoding, and talos-2 is ppc64le, so --powerpc would
# not match the little-endian branch encoding and would yield no useful size
# reduction.  It is safe rather than forbidden, since the decoder is already
# present (config/linux-talos-2.config sets CONFIG_XZ_DEC_POWERPC=y); it would
# just be pointless.  See doc/build-freshness.md "Why no BCJ filter on non-x86".
ifeq "$(CONFIG_TARGET_ARCH)" "x86"
INITRD_XZ_ARCH_FILTER := --x86
else
INITRD_XZ_ARCH_FILTER :=
endif

ifneq "$(BOARD_TARGETS)" ""
include $(foreach TARGET,$(BOARD_TARGETS),targets/$(TARGET).mk)
endif

# Create directories if they don't already exist
BUILD_LOG	:= $(shell mkdir -p "$(log_dir)")
PACKAGES	:= $(shell mkdir -p "$(packages)")

# record the build date / git hashes and other files here
HASHES		:= $(board_build)/hashes.txt
SIZES		:= $(board_build)/sizes.txt

# Create the board output directory if it doesn't already exist. Skip for
# compare-zip-only invocations so inspecting an archive preserves the board's
# existing build manifests.
ifneq ($(if $(MAKECMDGOALS),$(if $(filter-out compare-zip,$(MAKECMDGOALS)),,skip),),skip)
BOARD_LOG	:= $(shell \
	mkdir -p "$(board_build)" ; \
	echo "$(DATE) $(GIT_HASH) $(GIT_STATUS)" > "$(HASHES)" ; \
	echo "$(DATE) $(GIT_HASH) $(GIT_STATUS)" > "$(SIZES)" ; \
)
endif

ifeq "y" "$(CONFIG_LINUX_BUNDLED)"
# Create empty initrd for initial kernel "without" initrd. Skip for
# compare-zip-only invocations so an existing build artifact is preserved.
ifneq ($(if $(MAKECMDGOALS),$(if $(filter-out compare-zip,$(MAKECMDGOALS)),,skip),),skip)
$(shell cpio -o < /dev/null > $(board_build)/initrd.cpio)
endif
endif

# If V is set in the environment, do not redirect the tee
# command to /dev/null.
ifeq "$V" ""
VERBOSE_REDIRECT := > /dev/null
# Not verbose, so we only show the header
define do =
	@echo "$(DATE) $1 $(2:$(pwd)/%=%)"
	@$3
endef
else
# Verbose, so we display what we are doing
define do =
	@echo "$(DATE) $1 $(2:$(pwd)/%=%)"
	$3
endef
endif


# Create a temporary directory for the initrd
initrd_dir		:= $(BOARD)
initrd_tmp_dir		:= $(shell mktemp -d)
initrd_tools_dir	:= $(initrd_tmp_dir)/tools
initrd_lib_dir		:= $(initrd_tools_dir)/lib
initrd_bin_dir		:= $(initrd_tools_dir)/bin
initrd_data_dir		:= $(initrd_tmp_dir)/data
modules-y += initrd

$(shell mkdir -p "$(initrd_lib_dir)" "$(initrd_bin_dir)" "$(initrd_data_dir)")

# We are running our own version of make,
# proceed with the build.

# Force pipelines to fail if any of the commands in the pipe fail
SHELL := /usr/bin/env bash
.SHELLFLAGS := -o pipefail -c

# Include the musl-cross-make module early so that $(CROSS) will
# be defined prior to any other module.
include modules/musl-cross-make

musl_dep	:= musl-cross-make
target		:= $(shell echo $(CROSS) | grep -Eoe '([^/]*?)-linux-musl')
arch		:= $(subst -linux-musl, , $(target))
heads_cc	:= $(CROSS)gcc \
	-fdebug-prefix-map=$(pwd)=heads \
	-gno-record-gcc-switches \
	-D__MUSL__ \
	--sysroot  $(INSTALL) \
	-isystem $(INSTALL)/include \
	-L$(INSTALL)/lib \

# Cross-compiling with pkg-config requires clearing PKG_CONFIG_PATH and setting
# both PKG_CONFIG_LIBDIR and PKG_CONFIG_SYSROOT_DIR.
# https://autotools.info/pkgconfig/cross-compiling.html
CROSS_TOOLS_NOCC := \
	AR="$(CROSS)ar" \
	LD="$(CROSS)ld" \
	STRIP="$(CROSS)strip" \
	NM="$(CROSS)nm" \
	OBJCOPY="$(CROSS)objcopy" \
	OBJDUMP="$(CROSS)objdump" \
	PKG_CONFIG_PATH= \
	PKG_CONFIG_LIBDIR="$(INSTALL)/lib/pkgconfig" \
	PKG_CONFIG_SYSROOT_DIR="$(INSTALL)" \

CROSS_TOOLS := \
	CC="$(heads_cc)" \
	$(CROSS_TOOLS_NOCC) \

# Compiler settings must trigger reconfiguration, not only a rebuild: modules
# such as OpenSSL read CROSS_TOOLS at Configure time and would otherwise keep
# the previous compiler in their generated build configuration.
compiler_env_sig := $(shell printf '%s\n' '$(heads_cc)' '$(CROSS_TOOLS)' | sha256sum | cut -d' ' -f1)
compiler_env_stamp := $(build)/compiler-env.sha256
$(compiler_env_stamp): FORCE
	@mkdir -p "$(dir $@)"
	@sig='$(compiler_env_sig)'; \
	if [ ! -r "$@" ] || [ "$$(cat "$@")" != "$$sig" ]; then \
		printf '%s\n' "$$sig" > "$@"; \
	fi

# Targets to build payload only
.PHONY: payload compare-zip
payload: $(build)/$(BOARD)/bzImage $(build)/$(initrd_dir)/initrd.cpio.xz

# Disassemble/compare update ZIPs for same-commit reproducibility.
# Usage: make BOARD=<board> compare-zip [ZIP=<update.zip>] [REF=<other.zip>] [EXTRACT=<dir>] [ROM_TOOLS=1] [IFD_PLATFORM=<name>]
compare-zip:
	@zip="$$ZIP"; ref="$$REF"; extract="$$EXTRACT"; rom_tools="$$ROM_TOOLS"; ifd_platform="$$IFD_PLATFORM"; \
	if [ -z "$$ifd_platform" ] && [ -n "$(CONFIG_COREBOOT_CONFIG)" ]; then \
		ifd_platform="$$(sed -n 's/^CONFIG_IFD_CHIPSET="\(.*\)"/\1/p' "$(CONFIG_COREBOOT_CONFIG)" 2>/dev/null || true)"; \
	fi; \
	set --; \
	if [ -n "$$extract" ]; then set -- "$$@" --extract "$$extract"; fi; \
	if [ "$$rom_tools" = 1 ]; then set -- "$$@" --rom-tools; fi; \
	if [ -n "$$ifd_platform" ]; then set -- "$$@" --ifd-platform "$$ifd_platform"; fi; \
	case "$$zip" in -*) zip="./$$zip" ;; esac; \
	case "$$ref" in -*) ref="./$$ref" ;; esac; \
	if [ -z "$$zip" ] && [ -n "$(CB_UPDATE_PKG_FILE)" ]; then zip="$(board_build)/$(CB_UPDATE_PKG_FILE)"; fi; \
	test -n "$$zip" || { echo "compare-zip: set ZIP=<update.zip> or BOARD with built package [REF=<other.zip>] [EXTRACT=<dir>] [ROM_TOOLS=1]" >&2; exit 2; }; \
	set -- "$$@" "$$zip"; \
	if [ -n "$$ref" ]; then set -- "$$@" "$$ref"; fi; \
	./bin/compare-update-zip.sh "$$@"

ifeq ($(CONFIG_COREBOOT), y)

# Legacy flash boards don't generate an update package, the only purpose of
# those boards is to be flashed over vendor firmware via an exploit.
ifneq ($(CONFIG_LEGACY_FLASH), y)
# Boards containing 'talos-2' build their own update package, which is not integrated with the ZIP method currently
ifneq ($(findstring talos-2, $(BOARD)),)
else
# Coreboot targets create an update package that can be applied with integrity
# verification before flashing (see flash-gui.sh).  The ZIP package format
# allows other metadata that might be needed to added in the future without
# breaking backward compatibility.
# --- UPDATE PACKAGE (ZIP) ---
#
# The update zip contains three files:
#   <rom-file>      - The Heads ROM image (16 MiB flashable image)
#   sha256sum.txt   - SHA-256 of the ROM only (for update integrity checks)
#   hashes.txt      - Per-file hash manifest for reproducibility
#                      verification (same-commit CI comparison) and
#                      future flash-gui.sh introspection: compare the
#                      current ROM's files against the update ZIP's
#                      hashes.txt to report which scripts, modules,
#                      or kernel changed before deciding to flash
$(board_build)/$(CB_UPDATE_PKG_FILE): $(board_build)/$(CB_OUTPUT_FILE)
	rm -rf "$(board_build)/update_pkg"
	rm -f "$@.tmp"
	mkdir -p "$(board_build)/update_pkg"
	cp "$<" "$(board_build)/update_pkg/"
	cp "$(HASHES)" "$(board_build)/update_pkg/"
	# Append the ROM entry to the update's hashes.txt copy; the
	# main $(HASHES) file is updated only later in the all: rule,
	# after the zip was already assembled.
	sha256sum "$(board_build:$(pwd)/%=%)/$(CB_OUTPUT_FILE)" >> "$(board_build)/update_pkg/$(notdir $(HASHES))"
	cd "$(board_build)/update_pkg" && sha256sum "$(CB_OUTPUT_FILE)" >sha256sum.txt
	# Pin member mtimes to the commit-derived timestamp, normalize their modes,
	# and drop zip's extended-timestamp/uid-gid extra fields (and run zip in
	# UTC) so the package is byte-identical for a given commit regardless of
	# the build host's clock, umask, or timezone.
	cd "$(board_build)/update_pkg" && \
		touch -d "@$(COMMIT_EPOCH)" "$(CB_OUTPUT_FILE)" sha256sum.txt "$(notdir $(HASHES))" && \
		chmod 644 "$(CB_OUTPUT_FILE)" sha256sum.txt "$(notdir $(HASHES))" && \
		ZIPOPT= ZIP= TZ=UTC zip -9 -X "$@.tmp" "$(CB_OUTPUT_FILE)" sha256sum.txt "$(notdir $(HASHES))" && \
		mv -f "$@.tmp" "$@"

# When payload is an explicit goal its measurement recipe also appends to the
# shared manifests. Order it before the ZIP snapshot so the packaged manifest
# is the same regardless of job scheduling.
ifneq ($(filter payload,$(MAKECMDGOALS)),)
$(board_build)/$(CB_UPDATE_PKG_FILE): | payload
endif

# Only add the hash and size if split_8mb4mb.mk is not included
ifeq ($(wildcard split_8mb4mb.mk),)
all: $(board_build)/$(CB_OUTPUT_FILE) $(board_build)/$(CB_UPDATE_PKG_FILE)
	@sha256sum $(board_build:$(pwd)/%=%)/$(CB_OUTPUT_FILE) | tee -a "$(HASHES)"
	@stat -c "%8s:%n" $(board_build:$(pwd)/%=%)/$(CB_OUTPUT_FILE) | tee -a "$(SIZES)"
else
all: $(board_build)/$(CB_OUTPUT_FILE) $(board_build)/$(CB_UPDATE_PKG_FILE)
endif
endif
endif

ifneq ($(CONFIG_COREBOOT_BOOTBLOCK),)
all: $(board_build)/$(CB_BOOTBLOCK_FILE)
endif

else ifeq ($(CONFIG_LINUXBOOT), y)
all: $(board_build)/$(LB_OUTPUT_FILE)
else
$(error "$(BOARD): neither CONFIG_COREBOOT nor CONFIG_LINUXBOOT is set?")
endif

all payload:
	@sha256sum $(<:$(pwd)/%=%) | tee -a "$(HASHES)"
	@stat -c "%8s:%n" $(<:$(pwd)/%=%) | tee -a "$(SIZES)"

# Validate coreboot CBFS size against IFD BIOS region
validate_cbfs_ifd:
ifneq ($(CONFIG_COREBOOT),)
	@echo "Validating $(BOARD) CBFS size against IFD BIOS region..."
	@$(pwd)/bin/validate_cbfs_ifd_fit.sh \
		--coreboot-dir "$(build)/$(coreboot_dir)" \
		--board-dir "$(build)/$(BOARD)" \
		--config "$(pwd)/$(CONFIG_COREBOOT_CONFIG)" || exit 1
	@echo "✓ CBFS configuration is valid"
else
	@echo "Board $(BOARD) does not use coreboot, skipping validation"
endif

# Auto-fix coreboot CBFS size to match IFD BIOS region
fix_cbfs_ifd:
ifneq ($(CONFIG_COREBOOT),)
	@echo "Auto-fixing $(BOARD) CBFS size to match IFD BIOS region..."
	@$(pwd)/bin/validate_cbfs_ifd_fit.sh \
		--coreboot-dir "$(build)/$(coreboot_dir)" \
		--board-dir "$(build)/$(BOARD)" \
		--config "$(pwd)/$(CONFIG_COREBOOT_CONFIG)" \
		--fix || exit 1
	@echo ""
	@echo "If CONFIG_CBFS_SIZE was adjusted, next build will use the new size."
else
	@echo "Board $(BOARD) does not use coreboot, nothing to fix"
endif

# Disable all built in rules
.INTERMEDIATE:
.SUFFIXES:
FORCE:

# Refresh the build-environment stamp only when the signature changes.
$(build_env_stamp): FORCE
	@mkdir -p "$(dir $@)"
	@sig='$(build_env_sig)'; \
	if [ ! -r "$@" ] || [ "$$(cat "$@")" != "$$sig" ]; then \
		printf '%s\n' "$$sig" > "$@"; \
	fi
# Refresh the musl build-environment stamp only when the signature changes.
$(musl_build_env_stamp): FORCE
	@mkdir -p "$(dir $@)"
	@sig='$(musl_build_env_sig)'; \
	if [ ! -r "$@" ] || [ "$$(cat "$@")" != "$$sig" ]; then \
		printf '%s\n' "$$sig" > "$@"; \
	fi

# Copies config while replacing predefined placeholders with actual values
# This is used in a command like 'this && $(call install_config ...) && that'
# so it needs to evaluate to a shell command.
define install_config =
	$(pwd)/bin/prepare_module_config.sh "$1" "$2" "$(board_build)" "$(BRAND_NAME)"
endef

# Make helpers to operate on lists of things
# Prefix is "smart" and doesn't add the prefix for absolute file paths
define prefix =
$(foreach _, $2, $(if $(patsubst /%,,$_),$1$_,$_))
endef
define map =
$(foreach _,$2,$(eval $(call $1,$_)))
endef

# Data files can be specified in modules/* to be added into data.cpio.
# Each module should set <modulename>_data += src|dst
# Example (in modules/ncurses):
#   ncurses_data += $(INSTALL)/usr/lib/terminfo/l/linux|etc/terminfo/l/linux
#
# The main Makefile will collect all data files from enabled modules:
#   $(call data,$(modules-y))

# Bring in all of the module definitions;
# these are the external pieces that will be downloaded and built
# as part of creating the Heads firmware image.
include modules/*

# Collect all data files from enabled modules
data_files :=
$(foreach m,$(modules-y),$(eval data_files += $($(m)_data)))

define bins =
$(foreach m,$1,$(call prefix,$(build)/$($m_dir)/,$($m_output)))
endef
define data =
$(foreach m,$1,$(call prefix,$(build)/$($m_dir)/,$($m_data)))
endef
define libs =
$(foreach m,$1,$(call prefix,$(build)/$($m_dir)/,$($m_libraries)))
endef

define outputs =
$(foreach m,$1,\
	$(call bins,$m)\
	$(call libs,$m)\
)
endef

#
# Build a cpio from a directory
#
define do-cpio =
	$(call do,CPIO     ,$1,\
		( cd "$2"; \
		find . \
		| cpio \
			--quiet \
			-H newc \
			-o \
		) \
		| ./bin/cpio-clean.pl \
		> "$1.tmp" \
	)
	@if ! cmp --quiet "$1.tmp" "$1" ; then \
		mv "$1.tmp" "$1" ; \
	else \
		echo "$(DATE) UNCHANGED $(1:$(pwd)/%=%)" ; \
		rm "$1.tmp" ; \
	fi
	@sha256sum "$(1:$(pwd)/%=%)" | tee -a "$(HASHES)"
	@stat -c "%8s:%n" "$(1:$(pwd)/%=%)" | tee -a "$(SIZES)"
	$(call do,HASHES   , $1,\
		( cd "$2"; \
		echo "-----" ; \
		find . -type f -print0 \
		| LC_ALL=C sort -z \
		| xargs -0 sha256sum ; \
		echo "-----" ; \
		) >> "$(HASHES)" \
	)
	$(call do,SIZES    , $1,\
		( cd "$2"; \
		echo "-----" ; \
		find . -type f -print0 \
		| LC_ALL=C sort -z \
		| xargs -0 stat -c "%8s:%n" ; \
		echo "-----" ; \
		) >> "$(SIZES)" \
	)
endef

define do-copy =
	$(call do,INSTALL  ,$1 => $2,\
		if cmp --quiet "$1" "$2" ; then \
			echo "$(DATE) UNCHANGED $(1:$(pwd)/%=%)" ; \
		fi ; \
		cp -a --remove-destination "$1" "$2" ; \
	)
	@sha256sum "$(2:$(pwd)/%=%)"
	@stat -c "%8s:%n" "$(2:$(pwd)/%=%)"
endef


#
# Generate the targets for a module.
#
# Special variables like $@ must be written as $$@ to avoid
# expansion during the first evaluation.
#
define define_module =
  # if they have not defined a separate base dir, define it
  # as the same as their build dir.
  $(eval $1_base_dir = $(or $($1_base_dir),$($1_dir)))
  # Dynamically defined modules must tell us what module file defined them
  $(eval $1_module_file = $(or $($1_module_file),$1))

  ifneq ("$($1_repo)","")
    $(eval $1_patch_name = $1$(if $($1_patch_version),-$($1_patch_version),))
    # First time:
    #   Checkout the tree instead and create the canary file with repo and
    #   revision so that we know that the files are all present and their
    #   version.  Submodules are _not_ checked out, because coreboot has
    #   many submodules that won't be used, let coreboot check out its own
    #   submodules during build
    #
    # Other times:
    #   If .canary contains the same repo and revision combination, do nothing.
    #   Otherwise, pull a new revision and checkout with update of submodules
    #
    # No signature hashes are checked in this case, since we don't have a
    # stable version to compare against.
    #
    # XXX: "git clean -dffx" is a hack for coreboot during commit switching, need
	#      module-specific cleanup action to get rid of it.
    $(build)/$($1_base_dir)/.canary: FORCE
	# Only the module's own board dir is wiped; $(build)/$(BOARD) is shared
	# and owned by the cpio/initrd targets.
	if [ ! -e "$$@" ] && [ ! -d "$(build)/$($1_base_dir)" ]; then \
		echo "INFO: .canary file and directory not found. Creating standalone clone of $($1_repo) at $(build)/$($1_base_dir)" && \
		mkdir -p "$(build)/$($1_base_dir)" && \
		cd "$(build)/$($1_base_dir)" && \
		echo "INFO: Initializing git repository" && \
		git init 2>/dev/null && \
		echo "INFO: Adding remote origin: $($1_repo)" && \
		git remote add origin $($1_repo) && \
		echo "INFO: Fetching commit $($1_commit_hash) (without recursing submodules)" && \
		git fetch origin $($1_commit_hash) --recurse-submodules=no && \
		echo "INFO: Resetting repository to commit $($1_commit_hash)" && \
		git reset --hard $($1_commit_hash) && \
		echo "INFO: Creating .canary file with repo and commit hash" && \
		echo -n '$($1_repo)|$($1_commit_hash)' > "$$@" ; \
	elif [ ! -e "$$@" ] || [ "$$$$(cat "$$@")" != '$($1_repo)|$($1_commit_hash)' ]; then \
		echo "INFO: .canary file missing or differs. Converting to standalone clone at $(build)/$($1_base_dir)" && \
		echo "INFO: Removing stale worktree reference if present" && \
		rm -f "$(build)/$($1_base_dir)/.git" 2>/dev/null; \
		cd "$(build)/$($1_base_dir)" && \
		echo "INFO: Initializing git repository" && \
		git init 2>/dev/null || true; \
		echo "INFO: Configuring remote origin: $($1_repo)" && \
		git remote remove origin 2>/dev/null || true; \
		git remote add origin $($1_repo) && \
		echo "INFO: Fetching commit $($1_commit_hash) (without recursing submodules)" && \
		git fetch origin $($1_commit_hash) --recurse-submodules=no && \
		echo "INFO: Resetting repository to commit $($1_commit_hash)" && \
		git reset --hard $($1_commit_hash) && \
		echo "INFO: Cleaning repository directory (including payloads and util/cbmem)" && \
		git clean -df && \
		git clean -dffx payloads util/cbmem && \
		echo "INFO: Synchronizing submodules" && \
		git submodule sync && \
		echo "INFO: Updating submodules (init and checkout)" && \
		git submodule update --init --checkout && \
		echo "INFO: Cleaning board-specific build directories to prevent stale artifacts" && \
		rm -rf "$(build)/$($1_base_dir)/$(BOARD)" && \
		echo "INFO: Recreating board directories" && \
		mkdir -p "$(build)/$(BOARD)" "$(build)/$($1_base_dir)/$(BOARD)" && \
		echo "INFO: Updating .canary file with new repo info" && \
		echo -n '$($1_repo)|$($1_commit_hash)' > "$$@" ; \
	fi
	if [ ! -e "$(build)/$($1_base_dir)/.patched" ]; then \
		echo "INFO: .patched file not found. Beginning patch application for $1" && \
		if [ -r patches/$($1_patch_name).patch ]; then \
			echo "INFO: Applying single patch file: patches/$($1_patch_name).patch" && \
			if ! git apply --verbose --reject --binary --directory build/$(CONFIG_TARGET_ARCH)/$($1_base_dir) < patches/$($1_patch_name).patch; then \
				echo "ERROR: Failed to apply patch: patches/$($1_patch_name).patch. Reversing and reapplying." && \
				git apply --reverse --verbose --reject --binary --directory build/$(CONFIG_TARGET_ARCH)/$($1_base_dir) < patches/$($1_patch_name).patch || true && \
				git apply --verbose --reject --binary --directory build/$(CONFIG_TARGET_ARCH)/$($1_base_dir) < patches/$($1_patch_name).patch || exit 1; \
			fi; \
		fi; \
		if [ -d patches/$($1_patch_name) ]; then \
			echo "INFO: Applying multiple patch files from directory: patches/$($1_patch_name)" && \
			for patch in patches/$($1_patch_name)/*.patch; do \
				echo "INFO: Applying patch file: $$$$patch" && \
				if ! git apply --verbose --reject --binary --directory build/$(CONFIG_TARGET_ARCH)/$($1_base_dir) < "$$$$patch"; then \
					echo "ERROR: Failed to apply patch: $$$$patch. Reversing and reapplying." && \
					git apply --reverse --verbose --reject --binary --directory build/$(CONFIG_TARGET_ARCH)/$($1_base_dir) < "$$$$patch" || true && \
					git apply --verbose --reject --binary --directory build/$(CONFIG_TARGET_ARCH)/$($1_base_dir) < "$$$$patch" || exit 1; \
				fi; \
			done; \
		fi; \
		echo "INFO: Patches applied successfully. Creating .patched file." && \
		touch "$(build)/$($1_base_dir)/.patched"; \
	fi
  else
    # Versioned modules (each version a separate module) don't need to include
    # the version a second time.  (The '-' separator is also omitted then.)
    # $1_patch_version can still be defined manually.
    $(eval $1_patch_version ?= $(if $(filter %-$($1_version),$1),,$($1_version)))
    $(eval $1_patch_name = $1$(if $($1_patch_version),-,)$($1_patch_version))
    # Fetch and verify the source tar file
    # wget creates it early, so we have to cleanup if it fails
    $(packages)/$($1_tar):
	$(call do,WGET,$($1_url),\
		WGET="$(WGET)" bin/fetch_source_archive.sh "$($1_url)" "$$@" "$($1_hash)"
	)

    # Target to fetch all packages, for seeding mirrors
    packages: $(packages)/$($1_tar)

    # Unpack the tar file and touch the canary so that we know
    # that the files are all present
    $(build)/$($1_base_dir)/.canary: $(packages)/$($1_tar)
	mkdir -p "$$(dir $$@)"
	tar -xf "$(packages)/$($1_tar)" $(or $($1_tar_opt),--strip 1) -C "$$(dir $$@)"
	if [ -r patches/$($1_patch_name).patch ]; then \
		echo "INFO: Applying single patch file: patches/$($1_patch_name).patch" && \
		if ! ( git apply --verbose --reject --binary --directory build/$(CONFIG_TARGET_ARCH)/$($1_base_dir) < patches/$($1_patch_name).patch ); then \
			echo "ERROR: Failed to apply patch: patches/$($1_patch_name).patch. Reversing and reapplying." && \
			( git apply --reverse --verbose --reject --binary --directory build/$(CONFIG_TARGET_ARCH)/$($1_base_dir) < patches/$($1_patch_name).patch ) || true && \
			( git apply --verbose --reject --binary --directory build/$(CONFIG_TARGET_ARCH)/$($1_base_dir) < patches/$($1_patch_name).patch ) || exit 1 ; \
		fi ; \
	fi ; \
	if [ -d patches/$($1_patch_name) ]; then \
		echo "INFO: Applying multiple patch files from directory: patches/$($1_patch_name)" && \
		for patch in patches/$($1_patch_name)/*.patch; do \
			echo "INFO: Applying patch file: $$$$patch" && \
			if ! ( git apply --verbose --reject --binary --directory build/$(CONFIG_TARGET_ARCH)/$($1_base_dir) < $$$$patch ); then \
				echo "ERROR: Failed to apply patch: $$$$patch. Reversing and reapplying." && \
				( git apply --reverse --verbose --reject --binary --directory build/$(CONFIG_TARGET_ARCH)/$($1_base_dir) < $$$$patch ) || true && \
				echo "INFO: Reapplying patch file: $$$$patch" && \
				( git apply --verbose --reject --binary --directory build/$(CONFIG_TARGET_ARCH)/$($1_base_dir) < $$$$patch ) || exit 1 ; \
			fi ; \
		done ; \
	fi
	if [ ! -e "$$@" ] && [ -e "$(build)/$($1_base_dir)/.patched" ]; then \
		echo "INFO: .canary file not found but .patched exists. Reversing and reapplying patches for $1" && \
		if [ -r patches/$($1_patch_name).patch ]; then \
			echo "INFO: Reversing single patch file: patches/$($1_patch_name).patch." && \
			( git apply --reverse --verbose --reject --binary --directory build/$(CONFIG_TARGET_ARCH)/$($1_base_dir) < patches/$($1_patch_name).patch ) || true && \
			echo "INFO: Reapplying single patch file: patches/$($1_patch_name).patch." && \
			( git apply --verbose --reject --binary --directory build/$(CONFIG_TARGET_ARCH)/$($1_base_dir) < patches/$($1_patch_name).patch ) || exit 1 ; \
		fi ; \
		if [ -d patches/$($1_patch_name) ]; then \
			echo "INFO: Reversing and reapplying multiple patch files from directory: patches/$($1_patch_name)" && \
			for patch in patches/$($1_patch_name)/*.patch; do \
				echo "INFO: Reversing patch file: $$$$patch" && \
				( git apply --reverse --verbose --reject --binary --directory build/$(CONFIG_TARGET_ARCH)/$($1_base_dir) < $$$$patch ) || true && \
				echo "INFO: Reapplying patch file: $$$$patch" && \
				( git apply --verbose --reject --binary --directory build/$(CONFIG_TARGET_ARCH)/$($1_base_dir) < $$$$patch ) || exit 1 ; \
			done ; \
		fi ; \
		rm -f "$(build)/$($1_base_dir)/.patched" ; \
	fi
	touch "$$@"
  endif

  # Allow the module to override the destination configuration file
  # via a relative path.  Linux uses this to have a per-board build.
  $(eval $1_config_file_path := $(build)/$($1_dir)/$(or $($1_config_file),.config))

  ifeq "$($1_config)" ""
    # There is no official .config file
    $($1_config_file_path): $(build)/$($1_base_dir)/.canary
	@mkdir -p $$(dir $$@)
	@touch "$$@"
  else
    # Copy the stored config file into the unpacked directory
    $($1_config_file_path): $($1_config) $(build)/$($1_base_dir)/.canary
	@mkdir -p $$(dir $$@)
	$(call do-copy,$($1_config),$$@)
  endif

  # The first time we have to wait for all the dependencies to be built
  # before we can configure the target. Once the dep has been built,
  # we only depend on it for a rebuild.
  $(eval $1_config_wait := $(foreach d,$($1_depends),\
	$(shell [ -r $(build)/$($d_dir)/.build ] || echo $d)))

  # Invalidate module outputs when the build or compiler environment changes;
  # rerunning the module submake is not enough because object rules do not depend
  # on these stamps.
  # Use `mostlyclean`, not `clean`: `make clean` removes shipped files listed in
  # CLEANFILES (e.g. tpm2-tss man/man7/tss2-tcti-swtpm.7) that are not
  # regenerated, breaking cached-tree rebuilds. `mostlyclean` drops only
  # compiled artifacts, which the find below also covers as a belt-and-braces.
  $(build)/$($1_dir)/.build_env_applied: $(if $(filter musl-cross-make,$1),$(musl_build_env_stamp),$(build_env_stamp)) $(compiler_env_stamp) $(build)/$($1_base_dir)/.canary
	@mkdir -p $$(dir $$@)
	@if [ -n "$(filter coreboot coreboot-%,$1)" ] && [ -z "$(filter coreboot-blobs-%,$1)" ]; then \
		_shared_stamp="$(build)/$($1_base_dir)/.toolchain_env_applied"; \
		if [ ! -r "$$$$_shared_stamp" ] || [ "$$$$(cat "$$$$_shared_stamp" 2>/dev/null)" != "$(build_env_sig)|$(compiler_env_sig)" ] || [ ! -e "$(build)/$($1_base_dir)/.heads-toolchain" ]; then \
			echo "$(DATE) CLEAN $1 shared toolchain (build env changed)"; \
			if [ -e "$(build)/$($1_base_dir)/.heads-toolchain" ] || [ -d "$(build)/$($1_base_dir)/util/crossgcc/xgcc" ]; then \
				rm -f "$(build)/$($1_base_dir)/.heads-toolchain" || exit 1; \
				rm -rf "$(build)/$($1_base_dir)/util/crossgcc/xgcc" || exit 1; \
			fi; \
			for _u in cbmem ifdtool; do \
				_d="$(build)/$($1_base_dir)/util/$$$$_u"; \
				[ -d "$$$$_d" ] || continue; \
				find "$$$$_d" -type f \( -name '*.o' -o -name '*.d' -o -name '*.a' \) -delete || true; \
				rm -f "$$$$_d/$$$$_u" || true; \
			done; \
			if [ "$(build)/$($1_base_dir)" != "$(COREBOOT_TOOLCHAIN_DIR)" ] && [ -n "$(COREBOOT_TOOLCHAIN_DIR)" ]; then \
				rm -f "$(COREBOOT_TOOLCHAIN_DIR)/.heads-toolchain" || exit 1; \
				rm -rf "$(COREBOOT_TOOLCHAIN_DIR)/util/crossgcc/xgcc" || exit 1; \
			fi; \
		fi; \
	fi
	@if [ ! -r "$$@" ] || [ "$$$$(cat $$@)" != "$(if $(filter musl-cross-make,$1),$(musl_build_env_sig),$(build_env_sig))|$(compiler_env_sig)" ]; then \
		echo "$(DATE) CLEAN $1 (build env changed)"; \
		if [ -e "$(build)/$($1_dir)/Makefile" ] || [ -e "$(build)/$($1_dir)/makefile" ]; then \
			$(MAKE) -C "$(build)/$($1_dir)" mostlyclean >/dev/null 2>&1 || $(MAKE) -C "$(build)/$($1_dir)" clean >/dev/null 2>&1 || true; \
		fi; \
		find "$(build)/$($1_dir)" \( -name '*.o' -o -name '*.a' -o -name '*.so' -o -name '*.so.*' -o -name '*.lo' -o -name '*.la' \) -type f -delete || exit 1; \
		rm -f "$(build)/$($1_dir)/.build" "$(dir $($1_config_file_path)).configured" || exit 1; \
		if [ "$1" = "musl-cross-make" ]; then rm -rf "$(pwd)/crossgcc/$(CONFIG_TARGET_ARCH)" || exit 1; find "$(build)/$($1_dir)" -type f -name '.lc_*' -delete 2>/dev/null || true; fi; \
		if [ -f "$(build)/$($1_base_dir)/.heads-toolchain" ] || [ -d "$(build)/$($1_base_dir)/util/crossgcc/xgcc" ]; then \
			rm -f "$(build)/$($1_base_dir)/.heads-toolchain" || exit 1; \
			rm -rf "$(build)/$($1_base_dir)/util/crossgcc/xgcc" || exit 1; \
		fi; \
		case "$1" in coreboot-blobs-*) ;; coreboot|coreboot-*) \
			if [ "$(build)/$($1_base_dir)" != "$(COREBOOT_TOOLCHAIN_DIR)" ] && [ -n "$(COREBOOT_TOOLCHAIN_DIR)" ]; then \
				rm -f "$(COREBOOT_TOOLCHAIN_DIR)/.heads-toolchain" || exit 1; \
				rm -rf "$(COREBOOT_TOOLCHAIN_DIR)/util/crossgcc/xgcc" || exit 1; \
			fi ;; \
		esac; \
		for _u in cbmem ifdtool; do \
			_d="$(build)/$($1_base_dir)/util/$$$$_u"; \
			[ -d "$$$$_d" ] || continue; \
			find "$$$$_d" -type f \( -name '*.o' -o -name '*.d' -o -name '*.a' \) -delete || true; \
			rm -f "$$$$_d/$$$$_u" || true; \
		done; \
	fi
	@if [ -n "$(filter coreboot coreboot-%,$1)" ] && [ -z "$(filter coreboot-blobs-%,$1)" ]; then \
		printf '%s\n' "$(build_env_sig)|$(compiler_env_sig)" > "$(build)/$($1_base_dir)/.toolchain_env_applied"; \
	fi
	@printf '%s\n' "$(if $(filter musl-cross-make,$1),$(musl_build_env_sig),$(build_env_sig))|$(compiler_env_sig)" > "$$@"

  # Use the module's configure variable to build itself
  # this has to wait for the dependencies to be built since
  # cross compilers and libraries might be messed up
  $(dir $($1_config_file_path)).configured: \
		$(compiler_env_stamp) \
		$(build)/$($1_dir)/.build_env_applied \
		$(build)/$($1_base_dir)/.canary \
		$(foreach d,$($1_config_wait),$(build)/$($d_dir)/.build) \
		$(if $(filter $(musl_dep),$($1_depends)),$(build)/$($(musl_dep)_dir)/.build) \
		$($1_config_file_path) \
		modules/$($1_module_file)
	@echo "$(DATE) CONFIG $1"
	@( \
		cd "$(build)/$($1_dir)" ; \
		echo "$($1_configure)"; \
		$($1_configure) \
	) \
		< /dev/null \
		2>&1 \
		| tee "$(log_dir)/$1.configure.log" \
		$(VERBOSE_REDIRECT)
	@touch "$$@"

  # Short hand for our module build target
  $1: \
	$(build)/$($1_dir)/.build \
	$(call outputs,$1) \

  # Target for all of the outputs, which depend on their dependent modules
  # being built, as well as this module being configured
  $(call outputs,$1): $(build)/$($1_dir)/.build

  # If any of the outputs are missing, we should force a rebuild
  # of the entire module
  $(eval $1.force = $(shell \
	stat $(call outputs,$1) >/dev/null 2>/dev/null || echo FORCE \
  ))

  #TODO: something better then removing .build: $($1.force) so that newt/ncurses are not rebuilt inconditionally?
  $(build)/$($1_dir)/.build: \
		$(build_env_stamp) \
		$(build)/$($1_dir)/.build_env_applied \
		$(foreach d,$($1_depends),$(build)/$($d_dir)/.build) \
		$(dir $($1_config_file_path)).configured \

	@echo "$(DATE) MAKE $1"
	+@( \
		echo "$(MAKE) \
			-C \"$(build)/$($1_dir)\" \
			$($1_target)" ;  \
		$(MAKE) \
			-C "$(build)/$($1_dir)" \
			$($1_target)  \
	) \
		< /dev/null \
		2>&1 \
		| tee "$(log_dir)/$1.log" \
		$(VERBOSE_REDIRECT) \
	|| ( \
		echo "tail $(log_dir)/$1.log"; \
		echo "-----"; \
		tail -20 "$(log_dir)/$1.log"; \
		exit 1; \
	)
	$(call do,DONE,$1,\
		touch $(build)/$($1_dir)/.build \
	)



  $1.clean:
	-$(RM) "$(build)/$($1_dir)/.configured"
	-$(MAKE) -C "$(build)/$($1_dir)" clean

endef

$(call map, define_module, $(modules-y))

# hack to force musl-cross-make to be built before musl
#$(build)/$(musl_dir)/.configured: $(build)/$(musl-cross-make_dir)/../../crossgcc/x86_64-linux-musl/bin/x86_64-musl-linux-gcc

#
# Install a file into the initrd, if it changed from
# the destination file.
#
define install =
	@-mkdir -p "$(dir $2)"
	$(call do,INSTALL,$2,cp -a --remove-destination "$1" "$2")
endef

#
# Files that should be copied into the initrd
# This should probably be done in a more scalable manner
#
define initrd_bin_add =
$(initrd_bin_dir)/$(notdir $1): $1
	$(call do,INSTALL-BIN,$$(<:$(pwd)/%=%),cp -a --remove-destination "$$<" "$$@")
	@$(CROSS)strip --preserve-dates "$$@" 2>&-; true
initrd_bins += $(initrd_bin_dir)/$(notdir $1)
endef

define initrd_lib_add =
$(initrd_lib_dir)/$(notdir $1): $1
	$(call do,INSTALL-LIB,$(1:$(pwd)/%=%),\
		$(CROSS)strip --preserve-dates -o "$$@" "$$<")
initrd_libs += $(initrd_lib_dir)/$(notdir $1)
endef

# Only some modules have binaries that we install
# Shouldn't this be specified in the module file?
#bin_modules-$(CONFIG_MUSL) += musl-cross-make
bin_modules-$(CONFIG_KEXEC) += kexec
bin_modules-$(CONFIG_TPMTOTP) += tpmtotp
bin_modules-$(CONFIG_PCIUTILS) += pciutils
bin_modules-$(CONFIG_FLASHROM) += flashrom
bin_modules-$(CONFIG_FLASHPROG) += flashprog
bin_modules-$(CONFIG_CRYPTSETUP) += cryptsetup
bin_modules-$(CONFIG_CRYPTSETUP2) += cryptsetup2
bin_modules-$(CONFIG_GPG) += gpg
bin_modules-$(CONFIG_GPG2) += gpg2
bin_modules-$(CONFIG_PINENTRY) += pinentry
bin_modules-$(CONFIG_LVM2) += lvm2
bin_modules-$(CONFIG_DROPBEAR) += dropbear
bin_modules-$(CONFIG_FLASHTOOLS) += flashtools
bin_modules-$(CONFIG_NEWT) += newt
bin_modules-$(CONFIG_CAIRO) += cairo
bin_modules-$(CONFIG_FBWHIPTAIL) += fbwhiptail
bin_modules-$(CONFIG_HOTPKEY) += hotp-verification
bin_modules-$(CONFIG_MSRTOOLS) += msrtools
bin_modules-$(CONFIG_NKSTORECLI) += nkstorecli
bin_modules-$(CONFIG_UTIL_LINUX) += util-linux
bin_modules-$(CONFIG_OPENSSL) += openssl
bin_modules-$(CONFIG_TPM2_TOOLS) += tpm2-tools
# TPM_ANY is defined by modules/tpm-gpio-reset (included via modules/* above);
# see there for the any-TPM gate.
bin_modules-$(TPM_ANY) += tpm-gpio-reset
bin_modules-$(CONFIG_BASH) += bash
bin_modules-$(CONFIG_POWERPC_UTILS) += powerpc-utils
bin_modules-$(CONFIG_IO386) += io386
bin_modules-$(CONFIG_IOPORT) += ioport
bin_modules-$(CONFIG_KBD) += kbd
bin_modules-$(CONFIG_ZSTD) += zstd
bin_modules-$(CONFIG_E2FSPROGS) += e2fsprogs
bin_modules-$(CONFIG_EXFATPROGS) += exfatprogs
bin_modules-$(CONFIG_NVMUTIL) += nvmutil

$(foreach m, $(bin_modules-y), \
	$(call map,initrd_bin_add,$(call bins,$m)) \
)

# Install the data for every module that we have built
$(foreach m, $(modules-y), \
	$(call map,initrd_data_add,$(call data,$m)) \
)
# Install the libraries for every module that we have built
$(foreach m, $(modules-y), \
	$(call map,initrd_lib_add,$(call libs,$m)) \
)

#
# hack to build cbmem from coreboot
# this must be built *AFTER* musl, but since coreboot depends on other things
# that depend on musl it should be ok.
#
COREBOOT_UTIL_DIR=$(build)/$(coreboot_base_dir)/util
ifeq ($(CONFIG_COREBOOT),y)
$(eval $(call initrd_bin_add,$(COREBOOT_UTIL_DIR)/cbmem/cbmem))
#$(eval $(call initrd_bin_add,$(COREBOOT_UTIL_DIR)/superiotool/superiotool))
#$(eval $(call initrd_bin_add,$(COREBOOT_UTIL_DIR)/inteltool/inteltool))
ifeq ($(CONFIG_IFDTOOL),y)
$(eval $(call initrd_bin_add,$(COREBOOT_UTIL_DIR)/ifdtool/ifdtool))
endif
endif

$(COREBOOT_UTIL_DIR)/cbmem/cbmem \
$(COREBOOT_UTIL_DIR)/superiotool/superiotool \
$(COREBOOT_UTIL_DIR)/inteltool/inteltool \
: $(build)/$(coreboot_base_dir)/.canary musl-cross-make
	+$(call do,MAKE,$(notdir $@),\
		$(MAKE) -C "$(dir $@)" $(CROSS_TOOLS) \
	)

# superio depends on zlib and pciutils
$(COREBOOT_UTIL_DIR)/superiotool/superiotool: \
	$(build)/$(zlib_dir)/.build \
	$(build)/$(pciutils_dir)/.build \

$(COREBOOT_UTIL_DIR)/ifdtool/ifdtool: $(build)/$(coreboot_base_dir)/.canary musl-cross-make
	+$(call do,MAKE,$(notdir $@),\
		$(MAKE) -C "$(dir $@)" $(CROSS_TOOLS) \
	)

#
# --- INITRD IMAGE CREATION ---
#
# The initrd is constructed from various bits and pieces
# The cpio-clean program is used ensure that the files
# always have the same timestamp and appear in the same order.
#
# The blobs/dev.cpio is also included in the Linux kernel
# and has a reproducible version of /dev/console.
#
# Only --check=crc32 (together with the kernel's CONFIG_RD_XZ) is required
# for the kernel to decompress the initrd; the preset=9e,... LZMA2 tuning
# below is ours.
#
# The padding is to ensure that if anyone wants to cat another
# file onto the initrd then the kernel will be able to find it.
#

initrd-y += $(pwd)/blobs/dev.cpio
initrd-y += $(build)/$(initrd_dir)/modules.cpio
initrd-y += $(build)/$(initrd_dir)/tools.cpio
initrd-y += $(build)/$(initrd_dir)/board.cpio
initrd-$(CONFIG_HEADS) += $(build)/$(initrd_dir)/heads.cpio

# --- DATA.CPIO STAGING AND CREATION ---

# Macro to handle staging of data files into the initrd temporary data directory
# Arguments:
#   1: Source path (file or directory)
#   2: Destination path inside initrd (relative path inside archive)
define stage_data_file =
$(initrd_data_dir)/$2: $1
	$(call do,INSTALL-DATA,$(1:$(pwd)/%=%) => $2,\
		mkdir -p "$(dir $(initrd_data_dir)/$2)"; \
		cp -R "$1" "$(initrd_data_dir)/$2"; \
	)
data_initrd_files += $(initrd_data_dir)/$2
endef

# Expand all data_files entries. Each entry: "src_path|dest_path"
$(foreach entry,$(data_files),\
  $(eval src := $(word 1,$(subst |, ,$(entry)))) \
  $(eval dst := $(word 2,$(subst |, ,$(entry)))) \
  $(eval $(call stage_data_file,$(src),$(dst))) \
)

# Rule to build final data.cpio archive from staged files
ifneq ($(strip $(data_files)),)
$(build)/$(initrd_dir)/data.cpio: $(data_initrd_files) FORCE
	$(call do-cpio,$@,$(initrd_data_dir))
	@$(RM) -rf "$(initrd_data_dir)"
initrd-y += $(build)/$(initrd_dir)/data.cpio
endif

# --- MODULES.CPIO ---

# modules.cpio is built from kernel modules staged in a temp dir by modules/linux
# The temp dir is cleaned up after cpio creation.
# (see modules/linux for details)

# --- TOOLS.CPIO ---

# tools.cpio is built from all binaries, libraries, and config staged in initrd_tools_dir
$(build)/$(initrd_dir)/tools.cpio: \
	$(initrd_bins) \
	$(initrd_libs) \
	$(initrd_tools_dir)/etc/config \
	FORCE
	$(call do-cpio,$@,$(initrd_tools_dir))
	@$(RM) -rf "$(initrd_tools_dir)"

# --- TOOLS.CPIO'S ETC/CONFIG  ---
#	This is board's config provided defaults (at compilation time)
#  Those defaults can be overriden by cbfs' config.user applied at init through cbfs-init.
#   To view overriden exports at runtime, simply run 'env' and review CONFIG_ exported variables
#   To view compilation time board's config; check /etc/config under recovery shell.
$(initrd_tools_dir)/etc/config: $(CONFIG)
	@mkdir -p $(dir $@)
	$(call do,INSTALL,$(CONFIG), \
		export \
			| grep ' CONFIG_' \
			| sed -e 's/^declare -x /export /' \
			-e 's/\\\"//g' \
			> $@ \
	)
	$(call do,HASH,$(GIT_HASH) $(GIT_STATUS) $(BOARD), \
		echo export GIT_HASH=\'$(GIT_HASH)\' \
		>> $@ ; \
		echo export GIT_STATUS=$(GIT_STATUS) \
		>> $@ ; \
		echo export CONFIG_BOARD=$(BOARD) \
		>> $@ ; \
		echo export CONFIG_BRAND_NAME=$(BRAND_NAME) \
		>> $@ ; \
	)

# --- BOARD.CPIO ---

# board.cpio is built from the board's initrd/ directory and contains 
#  board-specific support scripts.
# FORCE ensures the recipe always runs so do-cpio can show "UNCHANGED" when
# content is unchanged (efficient rebuild while maintaining consistent output)
BOARD_INITRD_DIR := $(dir $(CONFIG))initrd
BOARD_INITRD_FILES := $(shell find $(BOARD_INITRD_DIR) -type f 2>/dev/null)
ifeq ($(BOARD_INITRD_FILES),)
$(build)/$(initrd_dir)/board.cpio:
	# Only create a board.cpio if the board has a initrd directory
	cpio -H newc -o </dev/null >"$@"
else
$(build)/$(initrd_dir)/board.cpio: $(BOARD_INITRD_FILES) FORCE
	$(call do-cpio,$@,$(BOARD_INITRD_DIR))
endif

# --- HEADS.CPIO ---

# heads.cpio is built from the initrd directory in the Heads tree
#  This is heads security policies, executed by board's CONFIG_BOOTSCRIPT at init
# FORCE ensures the recipe always runs so do-cpio can show "UNCHANGED" when
# content is unchanged (efficient rebuild while maintaining consistent output)
# Use find to get file list - regular files only, evaluated at make time
HEADS_INITRD_FILES := $(shell find $(pwd)/initrd -type f 2>/dev/null)
$(build)/$(initrd_dir)/heads.cpio: $(HEADS_INITRD_FILES) FORCE
	$(call do-cpio,$@,$(pwd)/initrd)

# do-cpio appends each component's section to the shared HASHES/SIZES
# manifests. Serialize the cpio writers in a fixed order so parallel make
# cannot reorder those sections and change the manifest for a given commit.
# The kernel install recipe also appends to the shared manifests; order it
# before the first cpio writer so its rows precede the cpio sections.
$(build)/$(initrd_dir)/modules.cpio: | $(build)/$(BOARD)/$(LINUX_IMAGE_FILE)
$(build)/$(initrd_dir)/tools.cpio: | $(build)/$(initrd_dir)/modules.cpio
$(build)/$(initrd_dir)/board.cpio: | $(build)/$(initrd_dir)/tools.cpio
ifneq ($(strip $(data_files)),)
$(build)/$(initrd_dir)/data.cpio: | $(build)/$(initrd_dir)/board.cpio
$(build)/$(initrd_dir)/heads.cpio: | $(build)/$(initrd_dir)/data.cpio
else
$(build)/$(initrd_dir)/heads.cpio: | $(build)/$(initrd_dir)/board.cpio
endif

# --- FINAL INITRD PACKAGING ---

# Initrd compression.  What each xz option does here:
#   --check=crc32    the kernel's XZ decoder rejects CRC64 (the .xz default);
#                    CRC32 is the strongest check it accepts.
#   --x86            BCJ filter; rewrites x86 relative branches and calls as
#                    absolute so LZMA2 sees repeated patterns.  x86-only, set
#                    by $(INITRD_XZ_ARCH_FILTER) above.
#   preset=9e        extreme LZMA2 preset; implies dict=64MiB.  Deliberately not
#                    lowered: a window smaller than the payload caps match
#                    distances (ratio can only get worse), while the only
#                    saving would be transient decoder memory -- the kernel
#                    unpacks an external initrd in multi-call mode, vmallocing
#                    the declared dictionary (~64MiB) until unpack finishes.
#   lc=4/lp=0/pb=1   LZMA2 context bits: literal-context 4, literal-position 0,
#                    position 1 (defaults 3/0/2).
#   mf=bt3,nice=128  match finder and nice length; encoder-only knobs, so the
#                    stream stays a plain LZMA2 stream.
#
# The chain must be BCJ then LZMA2; a bare -9/-9e cannot be combined with
# --x86 (it replaces the chain) and a trailing preset silently drops earlier
# filter options, so the level rides on the LZMA2 filter as preset=9e.  The
# old --lzma2=dict=1MiB -9 (dict=1MiB added in 54cded7f595) never took effect,
# because -9 replaced the chain.
#
# The filter string must live in a variable: make splits $(call) arguments on
# commas before expansion, so a literal comma in the recipe would be taken as
# an argument separator and truncate the filter list.
INITRD_XZ_FILTER := --lzma2=preset=9e,lc=4,lp=0,pb=1,mf=bt3,nice=128

$(build)/$(initrd_dir)/initrd.cpio.xz: $(initrd-y) FORCE
	$(call do,CPIO-XZ  ,$@,\
	$(pwd)/bin/cpio-clean.pl \
		$(filter-out FORCE,$^) \
	| xz \
		--check=crc32 \
		$(INITRD_XZ_ARCH_FILTER) \
		$(INITRD_XZ_FILTER) \
	| dd bs=512 conv=sync status=none > "$@.tmp" \
	)
	@if ! cmp --quiet "$@.tmp" "$@" ; then \
		mv "$@.tmp" "$@" ; \
	else \
		echo "$(DATE) UNCHANGED $(@:$(pwd)/%=%)" ; \
		rm "$@.tmp" ; \
	fi
	@sha256sum "$(@:$(pwd)/%=%)" | tee -a "$(HASHES)"
	@stat -c "%8s:%n" "$(@:$(pwd)/%=%)" | tee -a "$(SIZES)"

# --- BUNDLED INITRD FOR POWERPC ---

bundle-$(CONFIG_LINUX_BUNDLED)	+= $(board_build)/$(LINUX_IMAGE_FILE).bundled
all: $(bundle-y)

# Ensure that the initrd depends on all of the modules that produce
# binaries for it
$(build)/$(initrd_dir)/tools.cpio: $(foreach d,$(bin_modules-y),$(build)/$($d_dir)/.build)


# List of all modules, excluding the slow to-build modules
modules-slow := musl musl-cross-make kernel_headers
module_dirs := $(foreach m,$(filter-out $(modules-slow),$(modules-y)),$($m_dir))

echo_modules:
	echo $(module_dirs)

modules.clean:
	for dir in $(module_dirs) \
	; do \
		$(MAKE) -C "build/${CONFIG_TARGET_ARCH}/$$dir" clean ; \
		rm -f "build/${CONFIG_TARGET_ARCH}/$$dir/.configured" ; \
	done

# Inject a GPG key into the image - this is most useful when testing in qemu,
# since we can't reflash the firmware in qemu to update the keychain.  Instead,
# inject the public key ahead of time.  Specify the location of the key with
# PUBKEY_ASC.
inject_gpg: $(board_build)/$(CB_OUTPUT_FILE_GPG_INJ)

$(board_build)/$(CB_OUTPUT_BASENAME)-gpg-injected.rom: $(board_build)/$(CB_OUTPUT_FILE) $(PUBKEY_ASC)
	@set -e; \
	src="$(board_build)/$(CB_OUTPUT_FILE)"; \
	tgt="$(board_build)/$(CB_OUTPUT_FILE_GPG_INJ)"; \
	key="$(PUBKEY_ASC)"; \
	meta="$(board_build)/$(CB_OUTPUT_FILE_GPG_INJ).meta"; \
	if [ -f "$$tgt" ] && [ -f "$$meta" ]; then \
		SRC_SHA256=$$(awk -F= '/^SRC_SHA256=/{print $$2}' "$$meta"); \
		KEY_SHA256=$$(awk -F= '/^KEY_SHA256=/{print $$2}' "$$meta"); \
		src_sum=$$(sha256sum "$$src" | awk '{print $$1}'); \
		key_sum=$$(sha256sum "$$key" | awk '{print $$1}'); \
		if [ "$$src_sum" = "$$SRC_SHA256" ] && [ "$$key_sum" = "$$KEY_SHA256" ]; then \
			echo "GPG injection up-to-date; skipping"; \
			exit 0; \
		fi; \
	fi; \
	cp "$$src" "$$tgt"; \
	./bin/inject_gpg_key.sh --cbfstool "$(build)/$(coreboot_dir)/cbfstool" "$$tgt" "$$key"; \
	SRC_SHA256=$$(sha256sum "$$src" | awk '{print $$1}'); \
	KEY_SHA256=$$(sha256sum "$$key" | awk '{print $$1}'); \
	printf 'SRC_SHA256=%s\nKEY_SHA256=%s\n' "$$SRC_SHA256" "$$KEY_SHA256" > "$$meta"






# --- Development helpers ---
# Development targets for moving boards between states

board.move_untested_to_tested:
	@echo "Moving $(BOARD) from UNTESTED to tested status"
	@set -e; exec 9>.circleci/board-move.lock; flock 9; \
	if [ -d "boards/$(BOARD)" ]; then SRC_DIR=boards; elif [ -d "unmaintained_boards/$(BOARD)" ]; then SRC_DIR=unmaintained_boards; else echo "Error: board $(BOARD) not found in boards/ or unmaintained_boards/"; exit 1; fi; \
	NEW_BOARD=$$(echo "$(BOARD)" | sed -E 's/(^EOL_|^)UNTESTED_/\1/'); \
	DST_DIR=boards; \
	if [ -e "$$DST_DIR/$$NEW_BOARD" ] && [ "$$SRC_DIR/$(BOARD)" != "$$DST_DIR/$$NEW_BOARD" ]; then echo "Error: destination $$DST_DIR/$$NEW_BOARD already exists"; exit 1; fi; \
	ci_tmp=$$(mktemp .circleci/config.yml.XXXXXX); cp .circleci/config.yml "$$ci_tmp" && sed -i -E -e "s/^(#?[[:space:]]*(name|target):[[:space:]]*[\x22\x27]?)$(BOARD)([\x22\x27]?[[:space:]]*(\\[[^]]*\\])?[\x22\x27]?[[:space:]]*)$$/\\1$$NEW_BOARD\\3/" -e "s/^(#?[[:space:]]*-[[:space:]]*[\x22\x27]?)$(BOARD)([\x22\x27]?[[:space:]]*(\\[[^]]*\\])?[\x22\x27]?[[:space:]]*)$$/\\1$$NEW_BOARD\\2/" "$$ci_tmp" || { rm -f "$$ci_tmp"; echo "Error: failed to stage .circleci/config.yml update for $(BOARD) -> $$NEW_BOARD; no files moved" >&2; exit 1; }; \
	mkdir -p "$$DST_DIR"; \
	if [ "$$SRC_DIR/$(BOARD)" != "$$DST_DIR/$$NEW_BOARD" ]; then git mv "$$SRC_DIR/$(BOARD)" "$$DST_DIR/$$NEW_BOARD" || { rm -f "$$ci_tmp"; exit 1; }; fi; \
	if [ -f "$$DST_DIR/$$NEW_BOARD/$(BOARD).config" ]; then \
		sed -i -E '/^(export[[:space:]]+)?CONFIG_(COREBOOT|LINUX)_CONFIG=/!s/$(BOARD)/'"$$NEW_BOARD"'/g' "$$DST_DIR/$$NEW_BOARD/$(BOARD).config"; \
		if [ "$(BOARD).config" != "$$NEW_BOARD.config" ]; then git mv "$$DST_DIR/$$NEW_BOARD/$(BOARD).config" "$$DST_DIR/$$NEW_BOARD/$$NEW_BOARD.config" || { rm -f "$$ci_tmp"; echo "Error: board config rename failed for $(BOARD) -> $$NEW_BOARD; staged CI discarded, board files partially moved" >&2; exit 1; }; fi; \
	fi; \
	mv "$$ci_tmp" .circleci/config.yml || { rm -f "$$ci_tmp"; echo "Error: failed to install .circleci/config.yml for $(BOARD) -> $$NEW_BOARD; board files were already moved - restore CI manually or rerun after fixing" >&2; exit 1; }; \
	echo "Operation completed for $(BOARD) -> $$NEW_BOARD"

board.move_unmaintained_to_tested:
	@echo "Moving $(BOARD) from unmaintained to tested status"
	@set -e; exec 9>.circleci/board-move.lock; flock 9; \
	if [ -d "unmaintained_boards/$(BOARD)" ]; then SRC_DIR=unmaintained_boards; elif [ -d "boards/$(BOARD)" ]; then SRC_DIR=boards; else echo "Error: board $(BOARD) not found in boards/ or unmaintained_boards/"; exit 1; fi; \
	NEW_BOARD=$$(echo "$(BOARD)" | sed -E 's/(^EOL_|^)UNMAINTAINED_/\1/'); \
	DST_DIR=boards; \
	if [ -e "$$DST_DIR/$$NEW_BOARD" ] && [ "$$SRC_DIR/$(BOARD)" != "$$DST_DIR/$$NEW_BOARD" ]; then echo "Error: destination $$DST_DIR/$$NEW_BOARD already exists"; exit 1; fi; \
		ci_tmp=$$(mktemp .circleci/config.yml.XXXXXX); awk -v b="$(BOARD)" -v nb="$$NEW_BOARD" 'function trimv(s){sub(/^[[:space:]]*(name|target):[[:space:]]*/,"",s); sub(/[[:space:]]*$$/,"",s); gsub(/^"|"$$/,"",s); gsub(/^\x27|\x27$$/,"",s); return s} function basev(s){s=trimv(s); sub(/[[:space:]]*\[[^]]*\][[:space:]]*$$/,"",s); sub(/[[:space:]]*$$/,"",s); gsub(/^"|"$$/,"",s); gsub(/^\x27|\x27$$/,"",s); return s} function flush(i,raw,line,v){if(!n)return; for(i=1;i<=n;i++){raw=blk[i]; sub(/^#/,"",raw); if(hit){line=raw; if(match(raw,/^[[:space:]]*(name|target):/)){v=basev(raw); if(v==b) sub(b,nb,line)}; print line}else print blk[i]} delete blk; n=0; hit=0; inb=0} /^#?      - [^:]*:[[:space:]]*$$/{flush(); inb=1; blk[++n]=$$0; next} inb{if($$0 ~ /^#?          /){blk[++n]=$$0; raw=$$0; sub(/^#/,"",raw); if(raw ~ /^[[:space:]]*(name|target):/ && basev(raw)==b) hit=1; next} flush()} {print} END{flush()}' .circleci/config.yml > "$$ci_tmp" && sed -i -E 's/^(#?[[:space:]]*-[[:space:]]*[\x22\x27]?)$(BOARD)([\x22\x27]?[[:space:]]*(\[[^]]*\])?[\x22\x27]?[[:space:]]*)$$/\1'"$$NEW_BOARD"'\2/' "$$ci_tmp" || { rm -f "$$ci_tmp"; echo "Error: failed to stage .circleci/config.yml update for $(BOARD) -> $$NEW_BOARD; no files moved" >&2; exit 1; }; \
	missing=$$(awk -v nb="$$NEW_BOARD" 'function trimv(s){sub(/^[[:space:]]*(name|target):[[:space:]]*/,"",s); sub(/[[:space:]]*$$/,"",s); gsub(/^"|"$$/,"",s); gsub(/^\x27|\x27$$/,"",s); return s} function basev(s){s=trimv(s); sub(/[[:space:]]*\[[^]]*\][[:space:]]*$$/,"",s); sub(/[[:space:]]*$$/,"",s); gsub(/^"|"$$/,"",s); gsub(/^\x27|\x27$$/,"",s); return s} function reqv(s){sub(/^[[:space:]]*-[[:space:]]*/,"",s); sub(/[[:space:]]*$$/,"",s); gsub(/^"|"$$/,"",s); gsub(/^\x27|\x27$$/,"",s); return s} function endblk(){if(!inb)return; bactive[bn]=active; bname[bn]=jname; btarget[bn]=jtarget; for(i=1;i<=rn;i++) breq[bn,i]=rq[i]; breqn[bn]=rn; inb=0} /^#?      - [^:]*:[[:space:]]*$$/{endblk(); bn++; inb=1; active=($$0 !~ /^#/); k=$$0; sub(/^#?[[:space:]]*-[[:space:]]*/,"",k); sub(/:[[:space:]]*$$/,"",k); jname=k; jtarget=""; rn=0; inreq=0; next} inb{raw=$$0; sub(/^#/,"",raw); if(raw ~ /^          /){if(raw ~ /^[[:space:]]*name:[[:space:]]*/) jname=trimv(raw); else if(raw ~ /^[[:space:]]*target:[[:space:]]*/) jtarget=trimv(raw); if(raw ~ /^[[:space:]]*requires:[[:space:]]*$$/) inreq=1; else if(raw ~ /^[[:space:]]*[A-Za-z0-9_-]+:/ && raw !~ /^[[:space:]]*-[[:space:]]*/) inreq=0; if(inreq && raw ~ /^[[:space:]]*-[[:space:]]+/) rq[++rn]=reqv(raw); next} endblk()} END{endblk(); pi=0; for(i=1;i<=bn;i++) if(bactive[i] && (basev(bname[i])==nb || basev(btarget[i])==nb)) pi=i; if(!pi) exit 0; for(j=1;j<=breqn[pi];j++){ok=0; for(i=1;i<=bn;i++) if(bactive[i] && bname[i]==breq[pi,j]){ok=1; break} if(!ok){print breq[pi,j]; exit 1}} exit 0}' "$$ci_tmp") || { rm -f "$$ci_tmp"; echo "Error: refusing to promote $(BOARD) -> $$NEW_BOARD: required seed job '$$missing' is inactive; promote it first" >&2; exit 1; }; \
	mkdir -p "$$DST_DIR"; \
	if [ "$$SRC_DIR/$(BOARD)" != "$$DST_DIR/$$NEW_BOARD" ]; then git mv "$$SRC_DIR/$(BOARD)" "$$DST_DIR/$$NEW_BOARD" || { rm -f "$$ci_tmp"; exit 1; }; fi; \
	if [ -f "$$DST_DIR/$$NEW_BOARD/$(BOARD).config" ]; then \
		sed -i -E '/^(export[[:space:]]+)?CONFIG_(COREBOOT|LINUX)_CONFIG=/!s/$(BOARD)/'"$$NEW_BOARD"'/g' "$$DST_DIR/$$NEW_BOARD/$(BOARD).config"; \
		if [ "$(BOARD).config" != "$$NEW_BOARD.config" ]; then git mv "$$DST_DIR/$$NEW_BOARD/$(BOARD).config" "$$DST_DIR/$$NEW_BOARD/$$NEW_BOARD.config" || { rm -f "$$ci_tmp"; echo "Error: board config rename failed for $(BOARD) -> $$NEW_BOARD; staged CI discarded, board files partially moved" >&2; exit 1; }; fi; \
	fi; \
	mv "$$ci_tmp" .circleci/config.yml || { rm -f "$$ci_tmp"; echo "Error: failed to install .circleci/config.yml for $(BOARD) -> $$NEW_BOARD; board files were already moved - restore CI manually or rerun after fixing" >&2; exit 1; }; \
	if ! grep -qP '^[[:space:]]*(name|target):[[:space:]]*[\x22\x27]?'$$NEW_BOARD'[\x22\x27]?[[:space:]]*$$' .circleci/config.yml; then echo "Warning: no active CircleCI build job found for $$NEW_BOARD; add job manually if ROM publishing is desired"; fi; \
	echo "Board $(BOARD) has been moved to tested status as $$NEW_BOARD"

board.move_untested_to_unmaintained:
	@echo "Moving $(BOARD) from UNTESTED to unmaintained status"
	@set -e; exec 9>.circleci/board-move.lock; flock 9; \
	if [ -d "boards/$(BOARD)" ]; then SRC_DIR=boards; elif [ -d "unmaintained_boards/$(BOARD)" ]; then SRC_DIR=unmaintained_boards; else echo "Error: board $(BOARD) not found in boards/ or unmaintained_boards/"; exit 1; fi; \
	NEW_BOARD=$$(echo '$(BOARD)' | sed -E 's/^EOL_UNTESTED_/EOL_UNMAINTAINED_/; s/^UNTESTED_/UNMAINTAINED_/'); \
	if awk -v b="$(BOARD)" 'function trimv(s){sub(/^[[:space:]]*(name|target):[[:space:]]*/,"",s); sub(/[[:space:]]*$$/,"",s); gsub(/^"|"$$/,"",s); gsub(/^\x27|\x27$$/,"",s); return s} function basev(s){s=trimv(s); sub(/[[:space:]]*\[[^]]*\][[:space:]]*$$/,"",s); sub(/[[:space:]]*$$/,"",s); gsub(/^"|"$$/,"",s); gsub(/^\x27|\x27$$/,"",s); return s} function reqv(s){sub(/^[[:space:]]*-[[:space:]]*/,"",s); sub(/[[:space:]]*$$/,"",s); gsub(/^"|"$$/,"",s); gsub(/^\x27|\x27$$/,"",s); return s} function endblk(){if(!inb)return; bactive[bn]=active; bname[bn]=jname; btarget[bn]=jtarget; for(i=1;i<=rn;i++) breq[bn,i]=rq[i]; breqn[bn]=rn; inb=0} /^#?      - [^:]*:[[:space:]]*$$/{endblk(); bn++; inb=1; active=($$0 !~ /^#/); k=$$0; sub(/^#?[[:space:]]*-[[:space:]]*/,"",k); sub(/:[[:space:]]*$$/,"",k); jname=k; jtarget=""; rn=0; inreq=0; next} inb{raw=$$0; sub(/^#/,"",raw); if(raw ~ /^          /){if(raw ~ /^[[:space:]]*name:[[:space:]]*/) jname=trimv(raw); else if(raw ~ /^[[:space:]]*target:[[:space:]]*/) jtarget=trimv(raw); if(raw ~ /^[[:space:]]*requires:[[:space:]]*$$/) inreq=1; else if(raw ~ /^[[:space:]]*[A-Za-z0-9_-]+:/ && raw !~ /^[[:space:]]*-[[:space:]]*/) inreq=0; if(inreq && raw ~ /^[[:space:]]*-[[:space:]]+/) rq[++rn]=reqv(raw); next} endblk()} END{endblk(); for(i=1;i<=bn;i++) if(bactive[i] && (basev(bname[i])==b || basev(btarget[i])==b)) cand[bname[i]]=1; for(i=1;i<=bn;i++) if(bactive[i]) for(j=1;j<=breqn[i];j++) if(breq[i,j] in cand){f=1; exit} exit(f?0:1)}' .circleci/config.yml; then echo "Error: refusing to demote CI job targeting $(BOARD) while it is required by active jobs; reassign seed/dependent jobs in .circleci/config.yml before move" >&2; exit 1; fi; \
	DST_DIR=unmaintained_boards; \
	if [ -e "$$DST_DIR/$$NEW_BOARD" ] && [ "$$SRC_DIR/$(BOARD)" != "$$DST_DIR/$$NEW_BOARD" ]; then echo "Error: destination $$DST_DIR/$$NEW_BOARD already exists"; exit 1; fi; \
		ci_tmp=$$(mktemp .circleci/config.yml.XXXXXX); awk -v b="$(BOARD)" -v nb="$$NEW_BOARD" 'function trimv(s){sub(/^[[:space:]]*(name|target):[[:space:]]*/,"",s); sub(/[[:space:]]*$$/,"",s); gsub(/^"|"$$/,"",s); gsub(/^\x27|\x27$$/,"",s); return s} function basev(s){s=trimv(s); sub(/[[:space:]]*\[[^]]*\][[:space:]]*$$/,"",s); sub(/[[:space:]]*$$/,"",s); gsub(/^"|"$$/,"",s); gsub(/^\x27|\x27$$/,"",s); return s} function flush(i,raw,line,v){if(!n)return; for(i=1;i<=n;i++){raw=blk[i]; sub(/^#/,"",raw); if(hit){line=raw; if(match(raw,/^[[:space:]]*(name|target):/)){v=basev(raw); if(v==b) sub(b,nb,line)}; print "#" line}else print blk[i]} delete blk; n=0; hit=0; inb=0} /^#?      - [^:]*:[[:space:]]*$$/{flush(); inb=1; blk[++n]=$$0; next} inb{if($$0 ~ /^#?          /){blk[++n]=$$0; raw=$$0; sub(/^#/,"",raw); if(raw ~ /^[[:space:]]*(name|target):/ && basev(raw)==b) hit=1; next} flush()} {print} END{flush()}' .circleci/config.yml > "$$ci_tmp" && sed -i -E 's/^(#?[[:space:]]*-[[:space:]]*[\x22\x27]?)$(BOARD)([\x22\x27]?[[:space:]]*(\[[^]]*\])?[\x22\x27]?[[:space:]]*)$$/\1'"$$NEW_BOARD"'\2/' "$$ci_tmp" || { rm -f "$$ci_tmp"; echo "Error: failed to stage .circleci/config.yml update for $(BOARD) -> $$NEW_BOARD; no files moved" >&2; exit 1; }; \
	mkdir -p "$$DST_DIR"; \
	if [ "$$SRC_DIR/$(BOARD)" != "$$DST_DIR/$$NEW_BOARD" ]; then git mv "$$SRC_DIR/$(BOARD)" "$$DST_DIR/$$NEW_BOARD" || { rm -f "$$ci_tmp"; exit 1; }; fi; \
	if [ -f "$$DST_DIR/$$NEW_BOARD/$(BOARD).config" ]; then \
		sed -i -E '/^(export[[:space:]]+)?CONFIG_(COREBOOT|LINUX)_CONFIG=/!s/$(BOARD)/'"$$NEW_BOARD"'/g' "$$DST_DIR/$$NEW_BOARD/$(BOARD).config"; \
		if [ "$(BOARD).config" != "$$NEW_BOARD.config" ]; then git mv "$$DST_DIR/$$NEW_BOARD/$(BOARD).config" "$$DST_DIR/$$NEW_BOARD/$$NEW_BOARD.config" || { rm -f "$$ci_tmp"; echo "Error: board config rename failed for $(BOARD) -> $$NEW_BOARD; staged CI discarded, board files partially moved" >&2; exit 1; }; fi; \
	fi; \
	mv "$$ci_tmp" .circleci/config.yml || { rm -f "$$ci_tmp"; echo "Error: failed to install .circleci/config.yml for $(BOARD) -> $$NEW_BOARD; board files were already moved - restore CI manually or rerun after fixing" >&2; exit 1; }; \
	echo "Operation completed for $(BOARD) -> $$NEW_BOARD (CircleCI build job commented out)"

board.move_tested_to_untested:
	@echo "Moving $(BOARD) from tested to UNTESTED status"
	@set -e; exec 9>.circleci/board-move.lock; flock 9; \
	if [ -d "boards/$(BOARD)" ]; then SRC_DIR=boards; elif [ -d "unmaintained_boards/$(BOARD)" ]; then SRC_DIR=unmaintained_boards; else echo "Error: board $(BOARD) not found in boards/ or unmaintained_boards/"; exit 1; fi; \
	NEW_BOARD=$$(echo "$(BOARD)" | sed -E 's/(^EOL_|^)/\1UNTESTED_/'); \
	DST_DIR=boards; \
	if [ -e "$$DST_DIR/$$NEW_BOARD" ] && [ "$$SRC_DIR/$(BOARD)" != "$$DST_DIR/$$NEW_BOARD" ]; then echo "Error: destination $$DST_DIR/$$NEW_BOARD already exists"; exit 1; fi; \
	ci_tmp=$$(mktemp .circleci/config.yml.XXXXXX); cp .circleci/config.yml "$$ci_tmp" && sed -i -E -e "s/^(#?[[:space:]]*(name|target):[[:space:]]*[\x22\x27]?)$(BOARD)([\x22\x27]?[[:space:]]*(\\[[^]]*\\])?[\x22\x27]?[[:space:]]*)$$/\\1$$NEW_BOARD\\3/" -e "s/^(#?[[:space:]]*-[[:space:]]*[\x22\x27]?)$(BOARD)([\x22\x27]?[[:space:]]*(\\[[^]]*\\])?[\x22\x27]?[[:space:]]*)$$/\\1$$NEW_BOARD\\2/" "$$ci_tmp" || { rm -f "$$ci_tmp"; echo "Error: failed to stage .circleci/config.yml update for $(BOARD) -> $$NEW_BOARD; no files moved" >&2; exit 1; }; \
	mkdir -p "$$DST_DIR"; \
	if [ "$$SRC_DIR/$(BOARD)" != "$$DST_DIR/$$NEW_BOARD" ]; then git mv "$$SRC_DIR/$(BOARD)" "$$DST_DIR/$$NEW_BOARD" || { rm -f "$$ci_tmp"; exit 1; }; fi; \
	if [ -f "$$DST_DIR/$$NEW_BOARD/$(BOARD).config" ]; then \
		sed -i -E '/^(export[[:space:]]+)?CONFIG_(COREBOOT|LINUX)_CONFIG=/!s/$(BOARD)/'"$$NEW_BOARD"'/g' "$$DST_DIR/$$NEW_BOARD/$(BOARD).config"; \
		if [ "$(BOARD).config" != "$$NEW_BOARD.config" ]; then git mv "$$DST_DIR/$$NEW_BOARD/$(BOARD).config" "$$DST_DIR/$$NEW_BOARD/$$NEW_BOARD.config" || { rm -f "$$ci_tmp"; echo "Error: board config rename failed for $(BOARD) -> $$NEW_BOARD; staged CI discarded, board files partially moved" >&2; exit 1; }; fi; \
	fi; \
	mv "$$ci_tmp" .circleci/config.yml || { rm -f "$$ci_tmp"; echo "Error: failed to install .circleci/config.yml for $(BOARD) -> $$NEW_BOARD; board files were already moved - restore CI manually or rerun after fixing" >&2; exit 1; }; \
	echo "Operation completed for $(BOARD) -> $$NEW_BOARD"

board.move_tested_to_EOL:
	@echo "Moving $(BOARD) to EOL status"
	@set -e; exec 9>.circleci/board-move.lock; flock 9; \
	if [ -d "boards/$(BOARD)" ]; then SRC_DIR=boards; elif [ -d "unmaintained_boards/$(BOARD)" ]; then SRC_DIR=unmaintained_boards; else echo "Error: board $(BOARD) not found in boards/ or unmaintained_boards/"; exit 1; fi; \
	NEW_BOARD=EOL_$$(echo "$(BOARD)" | sed -E 's/^EOL_//'); \
	DST_DIR=$$SRC_DIR; \
	if [ -e "$$DST_DIR/$$NEW_BOARD" ] && [ "$$SRC_DIR/$(BOARD)" != "$$DST_DIR/$$NEW_BOARD" ]; then echo "Error: destination $$DST_DIR/$$NEW_BOARD already exists"; exit 1; fi; \
	ci_tmp=$$(mktemp .circleci/config.yml.XXXXXX); cp .circleci/config.yml "$$ci_tmp" && sed -i -E -e "s/^(#?[[:space:]]*(name|target):[[:space:]]*[\x22\x27]?)$(BOARD)([\x22\x27]?[[:space:]]*(\\[[^]]*\\])?[\x22\x27]?[[:space:]]*)$$/\\1$$NEW_BOARD\\3/" -e "s/^(#?[[:space:]]*-[[:space:]]*[\x22\x27]?)$(BOARD)([\x22\x27]?[[:space:]]*(\\[[^]]*\\])?[\x22\x27]?[[:space:]]*)$$/\\1$$NEW_BOARD\\2/" "$$ci_tmp" || { rm -f "$$ci_tmp"; echo "Error: failed to stage .circleci/config.yml update for $(BOARD) -> $$NEW_BOARD; no files moved" >&2; exit 1; }; \
	if [ "$$SRC_DIR/$(BOARD)" != "$$DST_DIR/$$NEW_BOARD" ]; then git mv "$$SRC_DIR/$(BOARD)" "$$DST_DIR/$$NEW_BOARD" || { rm -f "$$ci_tmp"; exit 1; }; fi; \
	if [ -f "$$DST_DIR/$$NEW_BOARD/$(BOARD).config" ]; then \
		sed -i -E '/^(export[[:space:]]+)?CONFIG_(COREBOOT|LINUX)_CONFIG=/!s/$(BOARD)/'"$$NEW_BOARD"'/g' "$$DST_DIR/$$NEW_BOARD/$(BOARD).config"; \
		if [ "$(BOARD).config" != "$$NEW_BOARD.config" ]; then git mv "$$DST_DIR/$$NEW_BOARD/$(BOARD).config" "$$DST_DIR/$$NEW_BOARD/$$NEW_BOARD.config" || { rm -f "$$ci_tmp"; echo "Error: board config rename failed for $(BOARD) -> $$NEW_BOARD; staged CI discarded, board files partially moved" >&2; exit 1; }; fi; \
	fi; \
	mv "$$ci_tmp" .circleci/config.yml || { rm -f "$$ci_tmp"; echo "Error: failed to install .circleci/config.yml for $(BOARD) -> $$NEW_BOARD; board files were already moved - restore CI manually or rerun after fixing" >&2; exit 1; }; \
	echo "Operation completed for $(BOARD) -> $$NEW_BOARD"

board.move_tested_to_unmaintained:
	@echo "Moving $(BOARD) from tested to unmaintained status"
	@set -e; exec 9>.circleci/board-move.lock; flock 9; \
	if [ -d "boards/$(BOARD)" ]; then SRC_DIR=boards; elif [ -d "unmaintained_boards/$(BOARD)" ]; then SRC_DIR=unmaintained_boards; else echo "Error: board $(BOARD) not found in boards/ or unmaintained_boards/"; exit 1; fi; \
	NEW_BOARD=$$(echo "$(BOARD)" | sed -E 's/(^EOL_|^)/\1UNMAINTAINED_/'); \
	if awk -v b="$(BOARD)" 'function trimv(s){sub(/^[[:space:]]*(name|target):[[:space:]]*/,"",s); sub(/[[:space:]]*$$/,"",s); gsub(/^"|"$$/,"",s); gsub(/^\x27|\x27$$/,"",s); return s} function basev(s){s=trimv(s); sub(/[[:space:]]*\[[^]]*\][[:space:]]*$$/,"",s); sub(/[[:space:]]*$$/,"",s); gsub(/^"|"$$/,"",s); gsub(/^\x27|\x27$$/,"",s); return s} function reqv(s){sub(/^[[:space:]]*-[[:space:]]*/,"",s); sub(/[[:space:]]*$$/,"",s); gsub(/^"|"$$/,"",s); gsub(/^\x27|\x27$$/,"",s); return s} function endblk(){if(!inb)return; bactive[bn]=active; bname[bn]=jname; btarget[bn]=jtarget; for(i=1;i<=rn;i++) breq[bn,i]=rq[i]; breqn[bn]=rn; inb=0} /^#?      - [^:]*:[[:space:]]*$$/{endblk(); bn++; inb=1; active=($$0 !~ /^#/); k=$$0; sub(/^#?[[:space:]]*-[[:space:]]*/,"",k); sub(/:[[:space:]]*$$/,"",k); jname=k; jtarget=""; rn=0; inreq=0; next} inb{raw=$$0; sub(/^#/,"",raw); if(raw ~ /^          /){if(raw ~ /^[[:space:]]*name:[[:space:]]*/) jname=trimv(raw); else if(raw ~ /^[[:space:]]*target:[[:space:]]*/) jtarget=trimv(raw); if(raw ~ /^[[:space:]]*requires:[[:space:]]*$$/) inreq=1; else if(raw ~ /^[[:space:]]*[A-Za-z0-9_-]+:/ && raw !~ /^[[:space:]]*-[[:space:]]*/) inreq=0; if(inreq && raw ~ /^[[:space:]]*-[[:space:]]+/) rq[++rn]=reqv(raw); next} endblk()} END{endblk(); for(i=1;i<=bn;i++) if(bactive[i] && (basev(bname[i])==b || basev(btarget[i])==b)) cand[bname[i]]=1; for(i=1;i<=bn;i++) if(bactive[i]) for(j=1;j<=breqn[i];j++) if(breq[i,j] in cand){f=1; exit} exit(f?0:1)}' .circleci/config.yml; then echo "Error: refusing to demote CI job targeting $(BOARD) while it is required by active jobs; reassign seed/dependent jobs in .circleci/config.yml before move" >&2; exit 1; fi; \
	DST_DIR=unmaintained_boards; \
	if [ -e "$$DST_DIR/$$NEW_BOARD" ] && [ "$$SRC_DIR/$(BOARD)" != "$$DST_DIR/$$NEW_BOARD" ]; then echo "Error: destination $$DST_DIR/$$NEW_BOARD already exists"; exit 1; fi; \
		ci_tmp=$$(mktemp .circleci/config.yml.XXXXXX); awk -v b="$(BOARD)" -v nb="$$NEW_BOARD" 'function trimv(s){sub(/^[[:space:]]*(name|target):[[:space:]]*/,"",s); sub(/[[:space:]]*$$/,"",s); gsub(/^"|"$$/,"",s); gsub(/^\x27|\x27$$/,"",s); return s} function basev(s){s=trimv(s); sub(/[[:space:]]*\[[^]]*\][[:space:]]*$$/,"",s); sub(/[[:space:]]*$$/,"",s); gsub(/^"|"$$/,"",s); gsub(/^\x27|\x27$$/,"",s); return s} function flush(i,raw,line,v){if(!n)return; for(i=1;i<=n;i++){raw=blk[i]; sub(/^#/,"",raw); if(hit){line=raw; if(match(raw,/^[[:space:]]*(name|target):/)){v=basev(raw); if(v==b) sub(b,nb,line)}; print "#" line}else print blk[i]} delete blk; n=0; hit=0; inb=0} /^#?      - [^:]*:[[:space:]]*$$/{flush(); inb=1; blk[++n]=$$0; next} inb{if($$0 ~ /^#?          /){blk[++n]=$$0; raw=$$0; sub(/^#/,"",raw); if(raw ~ /^[[:space:]]*(name|target):/ && basev(raw)==b) hit=1; next} flush()} {print} END{flush()}' .circleci/config.yml > "$$ci_tmp" && sed -i -E 's/^(#?[[:space:]]*-[[:space:]]*[\x22\x27]?)$(BOARD)([\x22\x27]?[[:space:]]*(\[[^]]*\])?[\x22\x27]?[[:space:]]*)$$/\1'"$$NEW_BOARD"'\2/' "$$ci_tmp" || { rm -f "$$ci_tmp"; echo "Error: failed to stage .circleci/config.yml update for $(BOARD) -> $$NEW_BOARD; no files moved" >&2; exit 1; }; \
	mkdir -p "$$DST_DIR"; \
	if [ "$$SRC_DIR/$(BOARD)" != "$$DST_DIR/$$NEW_BOARD" ]; then git mv "$$SRC_DIR/$(BOARD)" "$$DST_DIR/$$NEW_BOARD" || { rm -f "$$ci_tmp"; exit 1; }; fi; \
	if [ -f "$$DST_DIR/$$NEW_BOARD/$(BOARD).config" ]; then \
		sed -i -E '/^(export[[:space:]]+)?CONFIG_(COREBOOT|LINUX)_CONFIG=/!s/$(BOARD)/'"$$NEW_BOARD"'/g' "$$DST_DIR/$$NEW_BOARD/$(BOARD).config"; \
		if [ "$(BOARD).config" != "$$NEW_BOARD.config" ]; then git mv "$$DST_DIR/$$NEW_BOARD/$(BOARD).config" "$$DST_DIR/$$NEW_BOARD/$$NEW_BOARD.config" || { rm -f "$$ci_tmp"; echo "Error: board config rename failed for $(BOARD) -> $$NEW_BOARD; staged CI discarded, board files partially moved" >&2; exit 1; }; fi; \
	fi; \
	mv "$$ci_tmp" .circleci/config.yml || { rm -f "$$ci_tmp"; echo "Error: failed to install .circleci/config.yml for $(BOARD) -> $$NEW_BOARD; board files were already moved - restore CI manually or rerun after fixing" >&2; exit 1; }; \
	echo "Operation completed for $(BOARD) -> $$NEW_BOARD (CircleCI build job commented out)"


#Dev cycles helpers:

# Helper function to overwrite coreboot git repo's .canary file with a bogus commit (.canary checked for matching commit on build)
#  TODO: Implement a cleaner solution to ensure files created by patches are properly deleted instead of requiring manual intervention.
define overwrite_canary_if_coreboot_git
	@echo "Checking for coreboot directory: build/${CONFIG_TARGET_ARCH}/coreboot-$(CONFIG_COREBOOT_VERSION)"
	if [ -d "build/${CONFIG_TARGET_ARCH}/coreboot-$(CONFIG_COREBOOT_VERSION)" ] && \
	   [ -d "build/${CONFIG_TARGET_ARCH}/coreboot-$(CONFIG_COREBOOT_VERSION)/.git" ]; then \
		echo "INFO: Recreating .canary file for 'build/${CONFIG_TARGET_ARCH}/coreboot-$(CONFIG_COREBOOT_VERSION)' with placeholder." && \
		echo BOGUS_COMMIT_ID > "build/${CONFIG_TARGET_ARCH}/coreboot-$(CONFIG_COREBOOT_VERSION)/.canary" && \
		echo "INFO: .canary file has been recreated." ; \
	else \
		echo "INFO: Coreboot directory or .git not found, skipping .canary overwrite." ; \
	fi
endef

real.clean:
	@echo "Removing module build output under build/ and clearing install/; downloaded sources (packages/) and crossgcc are left intact."
	for dir in \
		$(module_dirs) \
		$(kernel_headers) \
	; do \
		if [ ! -z "$$dir" ]; then \
			rm -rf "build/${CONFIG_TARGET_ARCH}/$$dir" ; \
		fi ; \
	done
	cd install && rm -rf -- *
	$(call overwrite_canary_if_coreboot_git)

real.gitclean:
	@echo "Removing all untracked and ignored files (git clean -fxd)."
	@echo "Git-tracked submodules and nested .git directories are preserved (e.g., coreboot forks)."
	git clean -fxd
	$(call overwrite_canary_if_coreboot_git)

real.gitclean_keep_packages:
	@echo "Removing all untracked and ignored files (git clean -fxd), keeping packages/."
	@echo "Preserves downloaded source tarballs in packages/ for reuse."
	git clean -fxd -e "packages"
	$(call overwrite_canary_if_coreboot_git)

real.remove_canary_files-extract_patch_rebuild_what_changed:
	@echo "Removing .canary files (build stamps) to force rebuild of board configurations."
	@echo "The next 'make' will then re-extract packages, re-apply patches, and rebuild changed targets (date-based)."
	@echo "It will also reinstall the necessary files under './install'."
	@echo "Limitations: If a patch creates a file in an extracted package directory, this approach may fail without further manual actions."
	@echo "In such cases, Git will inform you about the file that couldn't be created as expected. Simply delete those files and relaunch the build."
	@echo "This approach economizes time since most build artifacts do not need to be rebuilt, as the file dates should be the same as when you originally built them."
	@echo "Only a minimal time is needed for rebuilding, which is also good for your SSD."
	@echo "*** USE THIS APPROACH FIRST ***"
	@echo "Removing ./build .canary files..."
	@find ./build/ -type f -name ".canary" -print -delete || true
	@echo "Removing install/*/* content..."
	@find ./install/*/* -print -exec rm -rf {} + 2>/dev/null || true
	@echo "Removing coreboot board related artifact directory: $(build)/$(coreboot_dir)"
	rm -rf "$(build)/$(coreboot_dir)"
	@echo "Removing coreboot board related artifacts directory $(board_build)"
	rm -rf "$(board_build)"
	$(call overwrite_canary_if_coreboot_git)

real.gitclean_keep_packages_and_build:
	@echo "Removing all untracked and ignored files (git clean -fxd), keeping packages/ and build/."
	@echo "Preserves downloaded sources and build artifacts for reuse."
	git clean -fxd -e "packages" -e "build"
	$(call overwrite_canary_if_coreboot_git)
