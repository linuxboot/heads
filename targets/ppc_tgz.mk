OUTPUT_PREFIX	:= heads-$(BOARD)-$(HEADS_GIT_VERSION)
BUNDLED_LINUX	:= $(OUTPUT_PREFIX)-zImage.bundled
OUTPUT_FILES	:= $(CB_OUTPUT_FILE) $(CB_BOOTBLOCK_FILE) $(BUNDLED_LINUX)

all: $(board_build)/$(BUNDLED_LINUX)
$(board_build)/$(BUNDLED_LINUX): $(board_build)/zImage.bundled
	$(call do-copy,$<,$@)

all: $(board_build)/$(OUTPUT_PREFIX).tgz
$(board_build)/$(OUTPUT_PREFIX).tgz: \
	$(addprefix $(board_build)/,$(OUTPUT_FILES))
	rm -rf $(board_build)/pkg # cleanup in case directory exists
	mkdir $(board_build)/pkg
	cp $^ $(board_build)/pkg
	cd $(board_build)/pkg && sha256sum * > sha256sum.txt
	# Deterministic tgz: member mtimes pinned to epoch 0, gzip stream
	# header stripped of its compression timestamp (gzip -n); the
	# package is byte-identical for a given commit regardless of the
	# build host's clock.
	cd $(board_build)/pkg && tar --sort=name --mtime=@0 -cf - * | gzip -n > $@.tmp && mv -f $@.tmp $@
	rm -r $(board_build)/pkg
