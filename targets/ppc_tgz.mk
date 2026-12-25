OUTPUT_PREFIX	:= heads-$(BOARD)-$(HEADS_GIT_VERSION)
BUNDLED_LINUX	:= $(OUTPUT_PREFIX)-zImage.bundled
OUTPUT_FILES	:= $(CB_OUTPUT_FILE) $(CB_BOOTBLOCK_FILE) $(BUNDLED_LINUX)

all: $(board_build)/$(BUNDLED_LINUX)
$(board_build)/$(BUNDLED_LINUX): $(board_build)/zImage.bundled
	$(call do-copy,$<,$@)

# The rom and bootblock records are appended to $(HASHES)/$(SIZES) once
# when the tgz is produced. The report prints on every default build
# (including an unchanged incremental build) so the same sections, labels,
# line formats, and order as the split_8mb4mb reporting recipe remain
# available for consecutive-build comparison.
all: $(board_build)/$(OUTPUT_PREFIX).tgz

$(board_build)/$(OUTPUT_PREFIX).tgz: \
	$(addprefix $(board_build)/,$(OUTPUT_FILES))
	rm -rf $(board_build)/pkg # cleanup in case directory exists
	mkdir $(board_build)/pkg
	cp $^ $(board_build)/pkg
	# Deterministic packaged manifest: copy the build manifest, then append
	# the ROM and bootblock entries in a fixed order (matching the zip
	# package pattern: hashes.txt carries build manifest plus delivered
	# artifact measurements; sha256sum.txt stays limited to delivered
	# binaries).
	cp "$(HASHES)" "$(board_build)/pkg/$(notdir $(HASHES))"
	sha256sum "$(board_build:$(pwd)/%=%)/$(CB_OUTPUT_FILE)" >> "$(board_build)/pkg/$(notdir $(HASHES))"
	sha256sum "$(board_build:$(pwd)/%=%)/$(CB_BOOTBLOCK_FILE)" >> "$(board_build)/pkg/$(notdir $(HASHES))"
	cd $(board_build)/pkg && sha256sum $(OUTPUT_FILES) > sha256sum.txt
	# Deterministic tgz (PR #2262 pattern): member mtimes pinned to epoch 0,
	# gzip stream header stripped of its compression timestamp (gzip -n);
	# the package is byte-identical for a given commit regardless of the
	# build host's clock. tar is written to a temp file before gzip so a tar
	# failure is not masked by gzip's exit status.
	cd $(board_build)/pkg && export LC_ALL=C && TAR_OPTIONS= tar --sort=name --mtime=@0 --owner=0 --group=0 --numeric-owner --mode=u=rw,go=r -cf $@.tar * && GZIP= gzip -n < $@.tar > $@.tmp && rm -f $@.tar && mv -f $@.tmp $@ || { rm -rf $@.tar $@.tmp $(board_build)/pkg; exit 1; }
	rm -r $(board_build)/pkg

# Manifest appends run in the report target (not the tgz recipe) so they
# execute on every default build, including an incremental build where the
# tgz is already current. Makefile truncates hashes/sizes on each parse.
.PHONY: ppc_tgz_report
all: ppc_tgz_report
ppc_tgz_report: $(board_build)/$(OUTPUT_PREFIX).tgz
	@sha256sum "$(board_build:$(pwd)/%=%)/$(CB_OUTPUT_FILE)" | tee -a "$(HASHES)" >/dev/null
	@sha256sum "$(board_build:$(pwd)/%=%)/$(CB_BOOTBLOCK_FILE)" | tee -a "$(HASHES)" >/dev/null
	@stat -c "%8s:%n" "$(board_build:$(pwd)/%=%)/$(CB_OUTPUT_FILE)" | tee -a "$(SIZES)" >/dev/null
	@stat -c "%8s:%n" "$(board_build:$(pwd)/%=%)/$(CB_BOOTBLOCK_FILE)" | tee -a "$(SIZES)" >/dev/null
	@echo ""
	@echo "----- Build output -----"
	@echo "Hashes:"
	@sha256sum "$(board_build:$(pwd)/%=%)/$(CB_OUTPUT_FILE)"
	@sha256sum "$(board_build:$(pwd)/%=%)/$(CB_BOOTBLOCK_FILE)"
	@sha256sum "$(board_build:$(pwd)/%=%)/$(BUNDLED_LINUX)"
	@sha256sum "$(board_build:$(pwd)/%=%)/$(OUTPUT_PREFIX).tgz"
	@echo ""
	@echo "Sizes:"
	@stat -c "%8s:%n" "$(board_build:$(pwd)/%=%)/$(CB_OUTPUT_FILE)"
	@stat -c "%8s:%n" "$(board_build:$(pwd)/%=%)/$(CB_BOOTBLOCK_FILE)"
	@stat -c "%8s:%n" "$(board_build:$(pwd)/%=%)/$(BUNDLED_LINUX)"
	@stat -c "%8s:%n" "$(board_build:$(pwd)/%=%)/$(OUTPUT_PREFIX).tgz"
	@echo ""
	@echo "Tgz: $(board_build:$(pwd)/%=%)/$(OUTPUT_PREFIX).tgz"
