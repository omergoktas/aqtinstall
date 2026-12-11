# Changelog

## v5.0.0 (2026-12-11)

### Added

- `aqt install-qtcreator <host> <version>`: installs a pinned prebuilt Qt Creator release directly into `<outputdir>` from `official_releases/qtcreator` with fallback to `archive/qtcreator`, preferring `qtcreator-signed.7z` on macOS, including `qtcreatorcdbext.7z` and `wininterrupt.7z` on Windows when present, and verifying every archive by SHA-256.
- `aqt list-qtcreator`: lists available Qt Creator versions (with `--archive`, `--spec`, and `--latest-version`).

### Changed

- Post-install patching in `Updater.update()` and `--noarchives` add-on installs now matches Qt 6's Maintenance Tool across desktop and cross-compiled builds (`qt.conf`, `target_qt.conf`, `lib/cmake/*.cmake`, `mkspecs/*.pri`, `qt-cmake` wrappers, `.prl`/`.pc`/`.la` files, and Unix execute bits on scripts from Windows-built archives).
- Dropped unused runtime dependency `patch-ng` and metapackage `bs4` (using `beautifulsoup4` directly).
- Simplified `.aqtinstall/` records to small `.json` files used for resume and skip-if-installed checks.
- Rewrote `README.md` as standalone documentation covering every supported command, option, and setting.

### Removed

- Subcommands: `install-tool`, `list-tool`, `install-src`, `install-doc`, `install-example`, `list-src`, `list-doc`, `list-example`, `install-qt-official`, `list-qt-official`, `uninstall-qt`, and `list-installed`.
- Options and legacy features: `--autodesktop`, `--use-official-installer`, `-E`/`--external`, `--internal`, `--extension`, `--extensions`, `winrt`, the `qt` target, and KDE Qt 5.15.2 source patching.
- Sphinx documentation tree, ReadTheDocs config, Azure Pipelines config, and legacy `ci/` fixtures.

## v4.4.3 (2026-11-29)

- Built Linux standalone binaries in Rocky Linux 9.0 with Astral's standalone Python 3.12 so they run on RHEL 9 (glibc 2.34) and newer.

## v4.4.2 (2026-11-29)

- Moved Linux standalone binary builds from Ubuntu 22.04 to Rocky Linux 9.

## v4.4.1 (2026-11-23)

- Added standalone PyInstaller release binaries (`aqt-<os>-<arch>`) for Linux, macOS, and Windows on AMD64 and ARM64.

## v4.4.0 (2026-11-17)

- Added `--UNSAFE-allow-missing-hash`; failing to download an `Updates.xml` checksum now stops the install by default.
- Pinned all direct, transitive, and build dependencies and raised the minimum Python version to 3.12.

## v4.3.0 (2026-11-16)

- Reused verified archives stored with `--keep --archive-dest <dir>` as a local download cache.

## v4.2.0 (2026-11-15)

- Added `install-qt --host-folder <folder>` for cross-compiled Qt 6 builds.

## v4.1.1 (2026-11-15)

- Fixed `HostPrefix` doubling in `bin/target_qt.conf` when adding a module to an existing Android or iOS build.
