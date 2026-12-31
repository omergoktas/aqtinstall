# Another Qt installer (`aqt`)

A command-line alternative to the official graphical Qt installer, for CI and terminal use. It downloads and installs prebuilt Qt binaries, add-on modules, documentation, examples, sources, tools, and Qt Creator directly from Qt's download mirrors.

This is Ömer Göktaş's fork of [aqtinstall](https://github.com/miurahr/aqtinstall), kept and versioned independently from 4.0.0 on. It is not published on PyPI.

## Install

Download the standalone binary for your platform from [Releases](https://github.com/omergoktas/aqtinstall/releases) (no Python required).

Or install from source (Python 3.12+ and git):

```sh
pip install git+https://github.com/omergoktas/aqtinstall@v4.6.0
```

If you use [mise](https://mise.jdx.dev), you can also install Qt or Qt Creator via [mise-qt](https://github.com/omergoktas/mise-qt) and [mise-qt-creator](https://github.com/omergoktas/mise-qt-creator), or pull a release binary directly with `github:omergoktas/aqtinstall`.

## Usage

Query available architectures and modules for a Qt version:

```sh
aqt list-qt windows desktop --arch 6.12.1
aqt list-qt windows desktop --modules 6.12.1 win64_msvc2022_64
```

Install Qt with add-on modules into a target directory:

```sh
aqt install-qt windows desktop 6.12.1 win64_msvc2022_64 -m qtimageformats -O C:/Qt
```

Install documentation for that version:

```sh
aqt install-doc windows 6.12.1 -O C:/Qt
```

Inspect or uninstall Qt builds, individual modules and documentation:

```sh
aqt list-installed -O C:/Qt
aqt uninstall-qt windows desktop 6.12.1 win64_msvc2022_64 -m qtimageformats -O C:/Qt
aqt uninstall-doc 6.12.1 -O C:/Qt
```

Install a mobile build against a specific desktop host Qt:

```sh
aqt install-qt all_os android 6.12.1 android_arm64_v8a --host-folder msvc2022_arm64 -O C:/Qt
```

List or install prebuilt Qt Creator releases:

```sh
aqt list-qtcreator
aqt install-qtcreator mac 21.0.0 -O ~/QtCreator
```

Run `aqt <command> --help` for all options. `aqt` does not modify environment variables such as `PATH` or `QT_PLUGIN_PATH`, so multiple Qt versions can coexist cleanly.

## What's different from upstream

Compared with upstream [miurahr/aqtinstall](https://github.com/miurahr/aqtinstall), this fork adds and changes the following:

- **Six-platform standalone binaries:** Every release ships PyInstaller executables for Linux, macOS, and Windows on both AMD64 and ARM64 (Linux binaries are built on Rocky Linux 9.0, glibc 2.34+).
- **Qt Maintenance Tool patching:** Post-install patching covers desktop, cross-compiled, and `--noarchives` add-on installs (`qt.conf`, `target_qt.conf`, CMake and `.pri` files, `qt-cmake` wrappers, `.prl`/`.pc`/`.la` files, and Unix execute bits), pointing `qt.conf` and `target_qt.conf` at `Docs/Qt-<version>` and `Examples/Qt-<version>` only when those folders exist.
- **Faster, resumable, cacheable installs:** Picks the fastest mirror and downloads large archives over multiple connections; skips already-installed archives so interrupted runs resume and adding modules downloads only the new ones; `--keep --archive-dest <dir>` reuses checksum-verified local archives as a download cache, which several installs can share.
- **Safe to stop at any moment:** An install, a removal or the patching may be interrupted or killed; the next run clears away what was left unfinished and ends as if nothing had happened. Several runs in the same folder take turns.
- **Qt 6.12.1's split modules:** Installs and lists the modules Qt keeps in separate repositories from 6.12.1 on, such as Qt Location and Qt 3D.
- **Inspect and uninstall:** Adds `aqt list-installed`, `aqt uninstall-qt` (full builds, individual modules or parts of Qt itself) and `aqt uninstall-doc`, and lets `install-qt` and `uninstall-qt` accept a Qt build's folder name (such as `gcc_arm64`) in place of host and architecture.
- **Explicit host kit for cross builds:** `install-qt --host-folder <folder>` names the desktop host Qt used by Android, iOS, and WebAssembly builds instead of guessing.
- **Qt Creator support:** Adds `aqt list-qtcreator` and `aqt install-qtcreator` for prebuilt Qt Creator packages from `official_releases` and `archive`.
- **Stricter defaults and clean home directory:** Fails if an `Updates.xml` checksum cannot be downloaded (override with `--UNSAFE-allow-missing-hash`), has no `--UNSAFE-ignore-hash`, pins every direct and transitive Python dependency, requires Python 3.12+, writes no `aqtinstall.log` unless `AQT_LOG_FILE` is set, and creates nothing in the home directory.

See the [ChangeLog](docs/CHANGELOG.rst) for the full release history.

## Documentation

- CLI reference and guides: [docs/](docs/) (and upstream's [Read the Docs](https://aqtinstall.readthedocs.io/en/latest/) for shared base commands)
- Release notes: [ChangeLog](docs/CHANGELOG.rst)

## Requirements

Only needed when installing from source (standalone binaries bundle Python and all dependencies):

- **Python:** 3.12 or newer (tested on 3.12 and 3.14)
- **Operating Systems:** Linux, macOS, Windows
- **Dependencies:** pinned in `pyproject.toml`

## License and copyright

This program is distributed under the MIT license.

Qt SDK and its related files are under their own licenses. When using aqtinstall, you agree to Qt's licenses. **aqtinstall installs the Qt SDK under its open-source (L)GPL terms.**

For details, see [Qt Licensing](https://doc.qt.io/qt-6/licensing.html) and [Licenses used in Qt 6](https://doc.qt.io/qt-6/licenses-used-in-qt.html).

## History

This program originated in the Kaidan project under the name [qli-installer](https://lnj.gitlab.io/post/qli-installer), and was extended by the [aqtinstall](https://github.com/miurahr/aqtinstall) project.

> [!NOTE]
> Qt packages are served by The Qt Company and its mirrors, which may remove end-of-support versions at any time.

> [!WARNING]
> This project is not affiliated with The Qt Company or The Qt Project. Please do not contact them for support with aqtinstall.
