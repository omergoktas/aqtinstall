# aqtinstall

`aqtinstall` (`aqt`) is a command-line installer for Qt SDK builds and prebuilt Qt Creator releases. It downloads archives directly from Qt's download servers (`https://download.qt.io` and its mirrors), verifies every download by SHA-256, extracts it, and patches installed Qt files so builds work immediately without running the interactive Qt Maintenance Tool.

## Installation

### Standalone binaries

Each tagged [GitHub release](https://github.com/omergoktas/aqtinstall/releases) attaches six standalone executables built with PyInstaller, so a CI runner or tool manager (such as `mise`) can run `aqt` without a Python installation:

- `aqt-linux-amd64`
- `aqt-linux-arm64`
- `aqt-macos-amd64`
- `aqt-macos-arm64`
- `aqt-windows-amd64.exe`
- `aqt-windows-arm64.exe`

The Linux binaries are built in Rocky Linux 9.0 with Astral's standalone Python 3.12 so they run on RHEL 9 (glibc 2.34) and newer distributions.

### Python package

`aqtinstall` requires Python 3.12 or newer. Every direct and transitive runtime dependency is pinned in [`pyproject.toml`](pyproject.toml).

```sh
pip install git+https://github.com/omergoktas/aqtinstall.git@v5.0.0
```

## Commands

### `install-qt`

Download, verify, extract, and patch a Qt SDK build and optional add-on modules:

```sh
aqt install-qt <host|folder> <target> <version|spec> [arch] [options]
```

**Positional arguments:**

- `host|folder`: Either a repository host (`linux`, `linux_arm64`, `mac`, `windows`, `windows_arm64`, `all_os`) or the name of the installed Qt build folder (`macos`, `gcc_64`, `gcc_arm64`, `msvc2022_64`, `msvc2022_arm64`, `android_arm64_v8a`, `ios_device`, and so on). When you pass a folder name, leave `arch` out and pass the full version such as `6.12.1`.
- `target`: `desktop`, `android`, `ios`, or `wasm`.
- `version|spec`: An exact version (`6.12.1`) or a `SimpleSpec` such as `6.12` or `>=6.10,<6.12` to resolve the newest matching release.
- `arch`: Target architecture when `host` is used (optional where a host and target have a default, such as `mac desktop` or `linux_arm64 desktop`).

**Options:**

- `-O`, `--outputdir DIR`: Destination root directory (default: current working directory). Qt installs into `<outputdir>/<version>/<build_folder>/`.
- `-m`, `--modules MOD...`: Extra modules to install alongside the base Qt packages (for example `qtimageformats qtshadertools`, or `all` for every module).
- `--archives NAME...`: Install only the named subset of archives from the base package and `debug_info`.
- `--noarchives`: Skip base packages and install only the modules given to `--modules`, while still patching module metadata files.
- `--host-folder FOLDER`: For cross-compiled Qt 6 builds (`android`, `ios`, `wasm`, and Windows `msvc_arm64`), name the desktop Qt folder whose host tools (`qmake`, `qtpaths`, CMake host helpers) this build calls. When omitted, `aqt` looks for an already-installed desktop Qt under `<outputdir>/<version>/`.
- `-b`, `--base URL`: Mirror base URL (default: `https://download.qt.io`).
- `--timeout SEC`: Connection and response timeout in seconds.
- `-k`, `--keep`: Keep downloaded archives instead of deleting them after extraction.
- `-d`, `--archive-dest DIR`: Directory where downloaded archives are stored (default: a temporary directory, or `.` when `--keep` is set without `-d`).
- `--dry-run`: Print the archives that would be downloaded and installed without modifying disk.
- `--UNSAFE-ignore-hash`: Skip SHA-256 verification of downloaded files.
- `--UNSAFE-allow-missing-hash`: Allow an `Updates.xml` whose checksum file cannot be downloaded instead of stopping with an error.

**Examples:**

```sh
# Install macOS desktop Qt with extra modules
aqt install-qt mac desktop 6.12.1 -m qtimageformats qtshadertools -O /opt/Qt

# Install Android ARM64 Qt using the build folder shorthand and explicit host desktop folder
aqt install-qt android_arm64_v8a android 6.12.1 --host-folder macos -m qtimageformats -O /opt/Qt

# Add a module to an existing installation without touching base archives
aqt install-qt mac desktop 6.12.1 --noarchives -m qtmultimedia -O /opt/Qt
```

### `list-qt`

Query Qt's repository for available targets, versions, architectures, modules, or archives:

```sh
aqt list-qt <host> [target] [--spec SPEC] [modifier]
```

**Modifiers** (mutually exclusive):

- `--latest-version`: Print only the newest version (optionally filtered by `--spec`).
- `--arch <VERSION|latest>`: Print available architectures for a Qt version.
- `--modules <VERSION|latest> <ARCH>`: Print available add-on module names.
- `--long-modules <VERSION|latest> <ARCH>`: Print a table with each module's display name, release date, and size.
- `--archives <VERSION|latest> <ARCH> [MOD...]`: Print individual archive names for Qt base or the listed modules.

**Examples:**

```sh
aqt list-qt mac
aqt list-qt mac desktop --spec "6.12"
aqt list-qt mac desktop --spec "6.12" --latest-version
aqt list-qt mac desktop --arch 6.12.1
aqt list-qt mac desktop --modules 6.12.1 clang_64
```

### `install-qtcreator`

Download, verify, and extract a pinned prebuilt Qt Creator release directly into `<outputdir>`:

```sh
aqt install-qtcreator <host> <version> [options]
```

Supported `host` values: `mac`, `linux`, `linux_arm64`, `windows`, `windows_arm64`.

`install-qtcreator` checks `official_releases/qtcreator/<major>.<minor>/<version>/installer_source/<platform>/` first and falls back to `archive/qtcreator/...` for older releases. On macOS it prefers `qtcreator-signed.7z` (falling back to `qtcreator.7z`); on Windows it also installs `qtcreatorcdbext.7z` and `wininterrupt.7z` when present in that release. It accepts the same `-O`, `-b`, `--timeout`, `-k`, `-d`, `--dry-run`, and `--UNSAFE-ignore-hash` options as `install-qt`.

```sh
aqt install-qtcreator mac 21.0.0 -O /opt/qtcreator/21.0.0
```

### `list-qtcreator`

List available Qt Creator releases:

```sh
aqt list-qtcreator [--archive] [--spec SPEC] [--latest-version] [-b URL] [--timeout SEC]
```

By default `list-qtcreator` lists versions under `official_releases/qtcreator`. Pass `--archive` to include older versions from `archive/qtcreator`.

```sh
aqt list-qtcreator
aqt list-qtcreator --latest-version
aqt list-qtcreator --archive --spec "14.0"
```

### `version` and `help`

```sh
aqt version
aqt help
```

## Verification, Resume, and Caching

- **SHA-256 verification:** Every downloaded `Updates.xml` and `.7z`/`.tar`/`.zip` archive is checked against its SHA-256 digest fetched from Qt's trusted mirror (`https://download.qt.io`), even when the file itself is downloaded from a fallback mirror. Missing or mismatched hashes fail the install unless `--UNSAFE-ignore-hash` or `--UNSAFE-allow-missing-hash` is explicitly passed.
- **Skip-if-installed and resume:** After each archive is extracted, `aqt` writes a small JSON record under `<outputdir>/.aqtinstall/`. On later runs, any archive whose record and sample files are still present on disk is skipped without re-downloading.
- **Reusable archive cache:** Passing `-k -d <cache_dir>` keeps downloaded archives in `<cache_dir>`. If a file with the expected SHA-256 already sits in `<cache_dir>`, `aqt` extracts it directly without downloading it again.

## Post-Install Patching

Qt's prebuilt archives embed Qt's CI staging paths. After extracting a Qt 6 build, `install-qt` applies the same relocations as Qt's Maintenance Tool across desktop and cross-compiled builds:

- Writes `bin/qt.conf` (and Unix `libexec/qt.conf`) with `Prefix`, `Documentation`, and `Examples` paths, and updates `bin/target_qt.conf` (`HostPrefix`, `HostData`, `HostLibraryExecutables`, `HostSpec`, `Documentation`, `Examples`) idempotently for cross-compiled targets.
- Replaces Qt CI build prefixes across `lib/cmake/*.cmake`, `mkspecs/*.pri`, `qt-cmake` wrapper scripts, and `.prl`, `.pc`, and `.la` files under `lib/`, `plugins/`, and `qml/`.
- Repairs backslash paths in Unix `bin/qt-configure-module`, restores Unix execute bits on scripts and `gradlew` unpacked from Windows-built archives, and writes `host-*.bat` wrappers for cross-compiled Windows MSVC ARM64 builds.

## Configuration and Logging

Default settings live in [`aqt/settings.ini`](aqt/settings.ini) (download concurrency, parallel connection limits, timeouts, base URL, trusted mirrors, blacklisted mirrors, and fallback mirrors). Override them with `-c <file.ini>` or the `AQT_CONFIG` environment variable.

Three mirror lists can also be overridden with comma-separated URLs in the environment:

- `AQT_MIRRORS_TRUSTED_MIRRORS`
- `AQT_MIRRORS_BLACKLIST`
- `AQT_MIRRORS_FALLBACKS`

By default `aqt` logs `INFO` and above to `stderr` and writes no log file. Set `AQT_LOG_FILE=/path/to/aqt.log` to also write a `DEBUG` log to disk, or `LOG_CFG=/path/to/logging.ini` to supply a custom Python `logging.config` file.

## License

MIT License. See [`LICENSE`](LICENSE).
