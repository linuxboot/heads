OUTPUT_PREFIX	:= heads-$(BOARD)-$(HEADS_GIT_VERSION)
BUNDLED_LINUX	:= $(OUTPUT_PREFIX)-zImage.bundled
OUTPUT_FILES	:= $(CB_OUTPUT_FILE) $(CB_BOOTBLOCK_FILE) $(BUNDLED_LINUX)

all: $(board_build)/$(BUNDLED_LINUX)
$(board_build)/$(BUNDLED_LINUX): $(board_build)/zImage.bundled
	$(call do-copy,$<,$@)

# End-of-build report, same sections, labels, line formats, and order as
# the split_8mb4mb reporting recipe, with the produced .tgz package line
# where a split board prints its zip line. The rom and bootblock records
# are appended to $(HASHES)/$(SIZES) like the split full-ROM records; the
# bundled zImage records belong to ppc_tgz_bundled_manifest, so the
# report prints that digest without appending a second record.
all: $(board_build)/$(OUTPUT_PREFIX).tgz
	@echo ""
	@echo "----- Build output -----"
	@echo "Hashes:"
	@sha256sum "$(board_build:$(pwd)/%=%)/$(CB_OUTPUT_FILE)" | tee -a "$(HASHES)"
	@sha256sum "$(board_build:$(pwd)/%=%)/$(CB_BOOTBLOCK_FILE)" | tee -a "$(HASHES)"
	@sha256sum "$(board_build:$(pwd)/%=%)/$(BUNDLED_LINUX)"
	@sha256sum "$(board_build:$(pwd)/%=%)/$(OUTPUT_PREFIX).tgz"
	@echo ""
	@echo "Sizes:"
	@stat -c "%8s:%n" "$(board_build:$(pwd)/%=%)/$(CB_OUTPUT_FILE)" | tee -a "$(SIZES)"
	@stat -c "%8s:%n" "$(board_build:$(pwd)/%=%)/$(CB_BOOTBLOCK_FILE)" | tee -a "$(SIZES)"
	@stat -c "%8s:%n" "$(board_build:$(pwd)/%=%)/$(BUNDLED_LINUX)"
	@stat -c "%8s:%n" "$(board_build:$(pwd)/%=%)/$(OUTPUT_PREFIX).tgz"
	@echo ""
	@echo "Tgz: $(board_build:$(pwd)/%=%)/$(OUTPUT_PREFIX).tgz"

$(board_build)/$(OUTPUT_PREFIX).tgz: \
	$(addprefix $(board_build)/,$(OUTPUT_FILES))
	rm -rf $(board_build)/pkg # cleanup in case directory exists
	mkdir $(board_build)/pkg
	cp $^ $(board_build)/pkg
	cd $(board_build)/pkg && sha256sum * > sha256sum.txt
	cd $(board_build)/pkg && tar zcf $@ *
	rm -r $(board_build)/pkg
