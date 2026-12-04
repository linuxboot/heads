# External boot maintenance and exitrd sources

This review package contains the four published dom0 maintenance components,
the five exitrd R4 components tested on the V560TU, and a bounded R5 revision of
the exitrd installer. The component source files retain their original bytes.

## Exitrd installer compatibility

R5 recognizes either of two complete prerequisite versions: the original V56
maintenance files, or the published version with the maintenance lock and
temporary-copy checksum check. It validates each complete set and rejects a mix
of versions. The four UUID assignments in `common.sh` are parsed as literal
values, never executed, and checked separately from the remaining source bytes.
The root UUID must match the running system.

This installer adds or verifies the five exitrd components. It does not upgrade
the four maintenance prerequisites. `datashur/` contains their published source
version, with UUID placeholders to configure for the intended installation.

The reviewed package versions remain dracut 103-4.fc41, systemd
256.17-1.fc41 and util-linux 2.40.4-1.fc41. SELinux support is unchanged. This is
a targeted implementation for review, not a distribution-independent installer.

## Commands on the intended dom0

After reviewing the source, the inspection command is:

```sh
sudo python3 -I exitrd-r5.py check
```

It reports the recognized prerequisite profile and exitrd state without creating
locks or changing files. The installation command is:

```sh
sudo python3 -I exitrd-r5.py install
```

Installation preserves existing identical components and refuses to overwrite
different files. If automatic inclusion is already enabled, only a complete,
identical installation is accepted and no components are rewritten. With no
automatic inclusion configuration present, the original staged-installation
behavior is retained. R5 does not create the automatic inclusion configuration.

Mutating operations acquire both the maintenance lock and the earlier exitrd
installer lock. Run the installer while normal kernel updates and direct dracut
commands are idle: those programs and the old maintenance CLI do not share all
these locks.

The retained `candidate`, `verify` and `uninstall-staged` commands keep their
original trial scope. `candidate` builds in the existing maintenance RAM
workspace and requires automatic inclusion to be absent. `verify` checks the
header and the separate exitrd payload. Its receipt is not the maintenance CLI's
activation receipt. There is no firmware, USB activation, reboot or shutdown
command in this installer.

The normal maintenance CLI still checks the header and base modules; it does not
automatically call the separate exitrd candidate verifier. Connecting these
checks is a further integration step. The exitrd build hook already aborts a
build when its payload builder fails. The exitrd itself provides a shutdown
environment in RAM, not a full physical-memory wipe.

## Reproduce the delivery and tests

From this directory:

```sh
python3 make-delivery.py
python3 -B -m unittest discover -s tests -p 'test_*.py'
python3 -B -m unittest discover -s exitrd/tests -p 'test_*.py'
```

Installer tests use synthetic files and mocked host checks. The exitrd tests use
inert archives and isolated mount namespaces; they do not run a shutdown. Test
results do not establish a fresh installation, boot or TPM unseal on hardware.
The generated delivery embeds the same five exitrd sources and profile data so
the installed component contents can be inspected before execution.
