#!/usr/bin/env python
#
# Copyright (C) 2019-2026 Hiroshi Miura <miurahr@linux.com>
#               2021-2024 David Dalcino
#               2023 iakov
#               2024-2025 J.D. Purcell
#               2024 tsteven4
#
# Permission is hereby granted, free of charge, to any person obtaining a copy of
# this software and associated documentation files (the "Software"), to deal in
# the Software without restriction, including without limitation the rights to
# use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of
# the Software, and to permit persons to whom the Software is furnished to do so,
# subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS
# FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR
# COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER
# IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN
# CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
import errno
import logging
import os
import re
import shutil
import stat
import subprocess
from logging import getLogger
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple, Union

import patch_ng as patch

from aqt.archives import TargetConfig
from aqt.exceptions import UpdaterError
from aqt.helper import RECORDS_FOLDER, UNFINISHED_FILE, Settings, replace_file
from aqt.metadata import ArchiveId, MetadataFactory, QtRepoProperty, SimpleSpec, Version

dir_for_version = QtRepoProperty.dir_for_version

# Ordered longest-first so drive-letter paths match whole rather than leaving a stray "C:".
UNPATCHED_PREFIXES: Tuple[str, ...] = (
    "c:/Users/qt/work/install",
    "C:/Users/qt/work/install",
    r"c:\Users\qt\work\install",
    r"C:\Users\qt\work\install",
    "/home/qt/work/install",
    "/Users/qt/work/install",
    r"\home\qt\work\install",
    r"\Users\qt\work\install",
)
UNPATCHED_PREFIX_PATTERN = re.compile("|".join(re.escape(p) for p in UNPATCHED_PREFIXES))
UNPATCHED_BIN_PATTERN = re.compile(rf"(?:{UNPATCHED_PREFIX_PATTERN.pattern})[/\\]bin")
UNPATCHED_TARGET_PATTERN = re.compile(rf"(?:{UNPATCHED_PREFIX_PATTERN.pattern})[/\\]target")
UNPATCHED_LIB_PATTERN = re.compile(rf"(?:{UNPATCHED_PREFIX_PATTERN.pattern})[/\\]lib")
UNPATCHED_CMAKE_PATH_PATTERN = re.compile(
    r"/Applications/CMake\.app/Contents/bin/cmake|[Cc]:[/\\]CMake[/\\]bin[/\\]cmake\.exe|/opt/cmake-[^/\s\"']+/bin/cmake"
)

CROSS_COMPILED_ARCHES = frozenset(
    {
        "ios",
        "ios_device",
        "ios_simulator_arm64",
        "ios_simulator_x86_64",
        "android",
        "android_x86_64",
        "android_arm64_v8a",
        "android_x86",
        "android_armv7",
        "wasm_32",
        "wasm_singlethread",
        "wasm_multithread",
        "win64_msvc2019_arm64",
        "win64_msvc2022_arm64_cross_compiled",
    }
)

UNIX_EXECUTABLE_SCRIPTS: Tuple[str, ...] = (
    "bin/qmake",
    "bin/qmake6",
    "bin/qtpaths",
    "bin/qtpaths6",
    "bin/qt-cmake",
    "bin/qt-cmake-create",
    "bin/qt-configure-module",
    "libexec/qt-cmake-private",
    "libexec/qt-cmake-standalone-test",
    "src/3rdparty/gradle/gradlew",
)


def _cmake_path(*parts: Union[str, Path]) -> str:
    return Path(*parts).as_posix().replace("\\", "/")


def _documentation_folder(base_dir: Union[str, Path], qt_version: str) -> Path:
    """The folder Qt's documentation of a version is installed into, as `install-doc` and Qt's
    Maintenance Tool do it."""
    return Path(base_dir) / "Docs" / f"Qt-{qt_version}"


def _examples_folder(base_dir: Union[str, Path], qt_version: str) -> Path:
    """The folder Qt's examples of a version are installed into, as `install-example` and Qt's
    Maintenance Tool do it."""
    return Path(base_dir) / "Examples" / f"Qt-{qt_version}"


def _qt_conf_text(base_dir: Union[str, Path], qt_version: str) -> str:
    """What a build's qt.conf holds. It names Docs/Qt-<version> and Examples/Qt-<version> only
    when those folders exist: without them, Qt uses the build's own doc and examples folders."""
    text = "[Paths]\nPrefix=..\n"
    if _examples_folder(base_dir, qt_version).is_dir():
        text += f"Examples=../../Examples/Qt-{qt_version}\n"
    if _documentation_folder(base_dir, qt_version).is_dir():
        text += f"Documentation=../../Docs/Qt-{qt_version}\n"
    return text


def _read_text(file: Path) -> Tuple[str, str]:
    """Reads a text file with its lines ended by a bare newline, as the patterns here expect,
    and returns with it the line ending the file itself uses, CRLF or LF."""
    with file.open(encoding="UTF-8", newline="") as f:
        text = f.read()
    ending = "\r\n" if text.count("\r\n") * 2 > text.count("\n") else "\n"
    return text.replace("\r\n", "\n"), ending


def _replace_in_non_comment_lines(text: str, replacer: Callable[[str], str]) -> str:
    lines = text.splitlines(keepends=True)
    changed = False
    for idx, line in enumerate(lines):
        if line.lstrip().startswith("#"):
            continue
        updated = replacer(line)
        if updated != line:
            lines[idx] = updated
            changed = True
    return "".join(lines) if changed else text


def _is_cross_compiled(target: TargetConfig) -> bool:
    return (
        target.arch in CROSS_COMPILED_ARCHES
        or target.arch.endswith("_cross_compiled")
        or target.target in ("android", "ios", "wasm")
    )


def _host_mkspec(os_name: str, desktop_arch_dir: str, host_prefix: Optional[Path] = None) -> str:
    if host_prefix is not None:
        host_info = host_prefix / "lib" / "cmake" / "Qt6HostInfo" / "Qt6HostInfoConfig.cmake"
        if host_info.is_file():
            try:
                match = re.search(
                    r'set\(\s*QT6_HOST_INFO_QMAKE_MKSPEC\s+"([^"]+)"\s*\)',
                    host_info.read_text("UTF-8"),
                )
            except (OSError, UnicodeDecodeError):
                match = None
            if match:
                return match.group(1)
    if os_name.startswith("linux"):
        return "linux-g++"
    if os_name == "mac":
        return "macx-clang"
    lower = desktop_arch_dir.lower()
    if "msvc" in lower:
        return "win32-arm64-msvc" if "arm64" in lower else "win32-msvc"
    if "llvm-mingw" in lower:
        return "win32-clang-g++"
    return "win32-g++"


def _ndk_host_tag(os_name: str) -> str:
    if os_name == "mac":
        return "darwin-x86_64"
    if os_name.startswith("linux"):
        return "linux-x86_64"
    if os_name.startswith("windows"):
        return "windows-x86_64"
    return f"{os_name}-x86_64"


def _tools_cmake_path(base_dir: str, os_name: str) -> str:
    if os_name.startswith("windows"):
        return base_dir.replace("/", "\\").rstrip("\\") + r"\Tools\CMake_64\bin\cmake.exe"
    if os_name == "mac":
        return base_dir.replace("\\", "/").rstrip("/") + "/Tools/CMake/CMake.app/Contents/bin/cmake"
    return base_dir.replace("\\", "/").rstrip("/") + "/Tools/CMake/bin/cmake"


class Updater:
    def __init__(self, prefix: Path, logger) -> None:
        self.logger = logger
        self.prefix = prefix
        self.qmake_path: Optional[Path] = None
        self.qconfigs: Dict[str, str] = {}

    def _write(self, file: Path, data: Union[str, bytes], *, ending: str = os.linesep, is_executable: bool = False) -> None:
        """Puts `data` in the place of `file` in one step, so that a run stopped meanwhile leaves
        either the old file or the new one, and keeps the file's permissions. A file that holds
        `data` already is left alone, so a Qt that needs no change may lie in a read-only folder."""
        file = file.resolve()
        content = data if isinstance(data, bytes) else data.replace("\n", ending).encode("UTF-8")
        mode = None
        if file.exists():
            mode = file.stat().st_mode
            wanted = mode | (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH if is_executable else 0)
            if wanted == mode and file.read_bytes() == content:
                return
            mode = wanted
        unfinished = self.prefix.parent.parent / RECORDS_FOLDER / f"{file.name}{UNFINISHED_FILE}"
        unfinished.parent.mkdir(exist_ok=True)
        try:
            unfinished.write_bytes(content)
            if mode is not None:
                os.chmod(unfinished, mode)
            replace_file(unfinished, file)
        except OSError as e:
            if e.errno != errno.EXDEV:
                raise
            # The Qt build is behind a link, on another disk
            shutil.copy(unfinished, file)
        finally:
            unfinished.unlink(missing_ok=True)

    def _patch_binfile(self, file: Path, key: bytes, newpath: bytes) -> None:
        """Patch binary file with key/value"""
        data = file.read_bytes()
        idx = data.find(key)
        if idx < 0:
            return
        assert len(newpath) < 256, "Qt Prefix path is too long(255)."
        oldlen = data[idx + len(key) :].find(b"\0")
        assert oldlen >= 0
        value = newpath + b"\0" * (oldlen - len(newpath))
        self._write(file, data[: idx + len(key)] + value + data[idx + len(key) + len(value) :])

    def _append_string(self, file: Path, val: str) -> None:
        """Append string to file"""
        data, ending = _read_text(file)
        self._write(file, data + val, ending=ending)

    def _patch_textfile(
        self, file: Path, old: Union[str, re.Pattern[str]], new: str, *, is_executable: bool = False
    ) -> None:
        data, ending = _read_text(file)
        if isinstance(old, re.Pattern):
            data = old.sub(lambda _match: new, data)
        else:
            data = data.replace(old, new)
        self._write(file, data, ending=ending, is_executable=is_executable)

    def _patch_textfile_if_changed(
        self, file: Path, transform: Callable[[str], str], *, is_executable: bool = False
    ) -> bool:
        if file.is_symlink() or not file.is_file():
            return False
        try:
            data, ending = _read_text(file)
        except UnicodeDecodeError:
            return False
        new_data = transform(data)
        if new_data == data:
            return False
        self.logger.info("Patching {}".format(file))
        self._write(file, new_data, ending=ending, is_executable=is_executable)
        return True

    def _iter_files(self, roots: Iterable[Path], pattern: str) -> Iterable[Path]:
        for root in roots:
            if not root.is_dir():
                continue
            for path in sorted(root.rglob(pattern)):
                if not path.is_symlink() and path.is_file():
                    yield path

    def _detect_qmake(self) -> bool:
        """detect Qt configurations from qmake."""
        for qmake_path in [
            self.prefix.joinpath("bin", "qmake"),
            self.prefix.joinpath("bin", "qmake.exe"),
        ]:
            if not qmake_path.exists():
                continue
            try:
                result = subprocess.run([str(qmake_path), "-query"], stdout=subprocess.PIPE)
            except (subprocess.SubprocessError, IOError, OSError):
                return False
            if result.returncode == 0:
                self.qmake_path = qmake_path
                for line in result.stdout.splitlines():
                    vals = line.decode("UTF-8").split(":", 1)
                    if len(vals) == 2:
                        self.qconfigs[vals[0]] = vals[1]
                return True
        return False

    def patch_prl(self, oldvalue: Optional[str] = None) -> None:
        def replacer(data: str) -> str:
            if oldvalue is not None:
                data = data.replace(oldvalue, "$$[QT_INSTALL_LIBS]")
            data = UNPATCHED_LIB_PATTERN.sub(lambda _match: "$$[QT_INSTALL_LIBS]", data)
            return UNPATCHED_PREFIX_PATTERN.sub(lambda _match: "$$[QT_INSTALL_PREFIX]", data)

        roots = (
            self.prefix / "lib",
            self.prefix / "plugins",
            self.prefix / "qml",
        )
        for prlfile in self._iter_files(roots, "*.prl"):
            self._patch_textfile_if_changed(prlfile, replacer)

    def patch_pkgconfig(self, oldvalue: Optional[str] = None, os_name: str = "") -> None:
        prefix_posix = _cmake_path(self.prefix)

        def replacer(data: str) -> str:
            if oldvalue is not None:
                data = data.replace(f"prefix={oldvalue}", f"prefix={prefix_posix}")
                if os_name == "mac":
                    data = data.replace(f"-F{oldvalue}/lib", f"-F{prefix_posix}/lib")
                data = data.replace(oldvalue, prefix_posix)
            return UNPATCHED_PREFIX_PATTERN.sub(lambda _match: prefix_posix, data)

        for pcfile in self._iter_files((self.prefix / "lib" / "pkgconfig",), "*.pc"):
            self._patch_textfile_if_changed(pcfile, replacer)

    def patch_libtool(self, oldvalue: Optional[str] = None, os_name: str = "") -> None:
        lib_posix = f"{_cmake_path(self.prefix)}/lib"

        def replacer(data: str) -> str:
            if oldvalue is not None:
                data = data.replace(f"libdir='={oldvalue}'", f"libdir='={lib_posix}'")
                data = data.replace(f"libdir='{oldvalue}'", f"libdir='{lib_posix}'")
                data = data.replace(f"-L={oldvalue}", f"-L={lib_posix}")
                data = data.replace(f"-L{oldvalue}", f"-L{lib_posix}")
                if os_name == "mac":
                    data = data.replace(f"-F={oldvalue}", f"-F={lib_posix}")
                    data = data.replace(f"-F{oldvalue}", f"-F{lib_posix}")
            return UNPATCHED_LIB_PATTERN.sub(lambda _match: lib_posix, data)

        for lafile in self._iter_files((self.prefix / "lib",), "*.la"):
            self._patch_textfile_if_changed(lafile, replacer)

    def patch_cmake_files(
        self,
        base_dir: str,
        version_dir: str,
        os_name: str = "",
        desktop_arch_dir: Optional[str] = None,
        *,
        is_cross_compiled: bool = False,
    ) -> None:
        """Patch Qt CI staging paths inside CMake configuration files."""
        del os_name
        cmake_base = _cmake_path(base_dir)
        cmake_prefix = _cmake_path(self.prefix)
        cmake_host = _cmake_path(base_dir, version_dir, desktop_arch_dir) if desktop_arch_dir is not None else None
        bi_prefixes = (
            f"/usr/local/Qt-{version_dir}",
            f"C:/Qt/Qt-{version_dir}",
            f"c:/Qt/Qt-{version_dir}",
        )
        host_path_re = re.compile(r'set\(__qt_platform_initial_qt_host_path "[^"]*"\)')
        host_cmake_re = re.compile(r'set\(__qt_platform_initial_qt_host_path_cmake_dir "[^"]*"\)')

        for cmake_file in self._iter_files((self.prefix / "lib" / "cmake",), "*.cmake"):
            name = cmake_file.name
            if is_cross_compiled and name == "Qt6Dependencies.cmake":
                if cmake_host is None:
                    continue

                def patch_deps(data: str, host: str = cmake_host) -> str:
                    data = host_path_re.sub(
                        lambda _m: f'set(__qt_platform_initial_qt_host_path "{host}")',
                        data,
                    )
                    data = host_cmake_re.sub(
                        lambda _m: f'set(__qt_platform_initial_qt_host_path_cmake_dir "{host}/lib/cmake")',
                        data,
                    )
                    return _replace_in_non_comment_lines(
                        data, lambda line: UNPATCHED_PREFIX_PATTERN.sub(lambda _m: host, line)
                    )

                self._patch_textfile_if_changed(cmake_file, patch_deps)
            elif is_cross_compiled and name == "qt.toolchain.cmake":
                if cmake_host is None:
                    continue
                existing_host_re = re.compile(re.escape(f"{cmake_base}/{version_dir}/") + r'[^/\s"\')]+')

                def patch_toolchain(data: str, host: str = cmake_host) -> str:
                    def line_replacer(line: str) -> str:
                        line = UNPATCHED_PREFIX_PATTERN.sub(lambda _m: host, line)
                        return existing_host_re.sub(lambda _m: host, line)

                    return _replace_in_non_comment_lines(data, line_replacer)

                self._patch_textfile_if_changed(cmake_file, patch_toolchain)
            elif name == "QtBuildInternalsExtra.cmake":

                def patch_build_internals(data: str) -> str:
                    def line_replacer(line: str) -> str:
                        if is_cross_compiled:
                            for bi_prefix in bi_prefixes:
                                line = line.replace(bi_prefix, cmake_base)
                            line = UNPATCHED_TARGET_PATTERN.sub(lambda _m: cmake_prefix, line)
                            if cmake_host is not None:
                                host: str = cmake_host
                                line = UNPATCHED_PREFIX_PATTERN.sub(lambda _m: host, line)
                            return line
                        return UNPATCHED_PREFIX_PATTERN.sub(lambda _m: cmake_prefix, line)

                    return _replace_in_non_comment_lines(data, line_replacer)

                self._patch_textfile_if_changed(cmake_file, patch_build_internals)
            else:

                def patch_generic_cmake(data: str) -> str:
                    def line_replacer(line: str) -> str:
                        if is_cross_compiled:
                            line = UNPATCHED_TARGET_PATTERN.sub(lambda _m: cmake_prefix, line)
                            if cmake_host is not None:
                                host: str = cmake_host
                                line = UNPATCHED_PREFIX_PATTERN.sub(lambda _m: host, line)
                            return line
                        return UNPATCHED_PREFIX_PATTERN.sub(lambda _m: cmake_prefix, line)

                    return _replace_in_non_comment_lines(data, line_replacer)

                self._patch_textfile_if_changed(cmake_file, patch_generic_cmake)

    def patch_pri_files(
        self,
        base_dir: str,
        version_dir: str,
        desktop_arch_dir: Optional[str] = None,
        *,
        is_cross_compiled: bool = False,
    ) -> None:
        """Patch Qt CI staging install prefixes inside mkspecs .pri files."""
        cmake_prefix = _cmake_path(self.prefix)
        cmake_host = _cmake_path(base_dir, version_dir, desktop_arch_dir) if desktop_arch_dir is not None else None

        def patch_pri(data: str) -> str:
            def line_replacer(line: str) -> str:
                if is_cross_compiled:
                    line = UNPATCHED_TARGET_PATTERN.sub(lambda _m: cmake_prefix, line)
                    if cmake_host is not None:
                        host: str = cmake_host
                        line = UNPATCHED_PREFIX_PATTERN.sub(lambda _m: host, line)
                    return line
                return UNPATCHED_PREFIX_PATTERN.sub(lambda _m: cmake_prefix, line)

            return _replace_in_non_comment_lines(data, line_replacer)

        for prifile in self._iter_files((self.prefix / "mkspecs",), "*.pri"):
            self._patch_textfile_if_changed(prifile, patch_pri)

    def patch_cmake_scripts(self, base_dir: str, os_name: str) -> None:
        """Patch Qt CI CMake paths in qt-cmake helper scripts."""
        new_cmake = _tools_cmake_path(base_dir, os_name)
        is_windows = os_name.startswith("windows")
        rel_scripts = (
            ("bin/qt-cmake.bat", "bin/qt-cmake-create.bat", "bin/qt-cmake-private.bat")
            if is_windows
            else ("bin/qt-cmake", "bin/qt-cmake-create", "libexec/qt-cmake-private")
        )
        for rel in rel_scripts:
            self._patch_textfile_if_changed(
                self.prefix / rel,
                lambda data: UNPATCHED_CMAKE_PATH_PATTERN.sub(lambda _m: new_cmake, data),
                is_executable=not is_windows,
            )

    def patch_qt_configure_module(self, os_name: str) -> None:
        """Fix Windows backslash separators in Unix qt-configure-module (QTBUG-120636, QTBUG-131810)."""
        if os_name.startswith("windows"):
            return
        script = self.prefix / "bin" / "qt-configure-module"
        self._patch_textfile_if_changed(
            script,
            lambda data: data.replace(
                r"/..\lib\cmake\Qt6/QtProcessConfigureArgs.cmake",
                "/../lib/cmake/Qt6/QtProcessConfigureArgs.cmake",
            ).replace(
                r"/..\lib\cmake\Qt6/QtWriteArgsFile.cmake",
                "/../lib/cmake/Qt6/QtWriteArgsFile.cmake",
            ),
            is_executable=True,
        )

    def restore_unix_permissions(self, os_name: str) -> None:
        """Restore Unix execute bits on scripts packaged on Windows build hosts."""
        if os_name.startswith("windows"):
            return
        exec_bits = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
        for rel in UNIX_EXECUTABLE_SCRIPTS:
            script = self.prefix / rel
            if script.is_symlink() or not script.is_file():
                continue
            mode = script.stat().st_mode
            if (mode & exec_bits) != exec_bits:
                os.chmod(str(script), mode | exec_bits)

    def patch_qmake(self) -> None:
        """Patch to qmake binary"""
        if self._detect_qmake():
            if self.qmake_path is None:
                return
            self.logger.info("Patching {}".format(str(self.qmake_path)))
            self._patch_binfile(
                self.qmake_path,
                key=b"qt_prfxpath=",
                newpath=bytes(str(self.prefix), "UTF-8"),
            )
            self._patch_binfile(
                self.qmake_path,
                key=b"qt_epfxpath=",
                newpath=bytes(str(self.prefix), "UTF-8"),
            )
            self._patch_binfile(
                self.qmake_path,
                key=b"qt_hpfxpath=",
                newpath=bytes(str(self.prefix), "UTF-8"),
            )

    def patch_qt_scripts(
        self, base_dir: str, version_dir: str, os_name: str, desktop_arch_dir: str, version: Version
    ) -> None:
        is_windows = os_name.startswith("windows")
        sep = "\\" if is_windows else "/"
        patched = sep.join([base_dir, version_dir, desktop_arch_dir, "bin"])
        # Also match an earlier patch to another sibling desktop folder so --host-folder changes stay idempotent.
        existing_host_bin = re.compile(
            re.escape(sep.join([base_dir, version_dir])) + re.escape(sep) + r"[^/\\\s\"']+" + re.escape(sep + "bin")
        )

        def patch_script(script_name: str) -> None:
            primary = self.prefix / "bin" / (script_name + ".bat" if is_windows else script_name)
            candidates: List[Path] = []
            if primary.is_file():
                candidates.append(primary)
            if is_windows:
                host_prefixed = self.prefix / "bin" / ("host-" + script_name + ".bat")
                if host_prefixed.is_file():
                    candidates.append(host_prefixed)
            if not candidates:
                # Preserve FileNotFoundError behavior when the expected primary script is missing.
                candidates.append(primary)
            for script_path in candidates:
                self.logger.info(f"Patching {script_path}")
                self._patch_textfile(script_path, UNPATCHED_BIN_PATTERN, patched, is_executable=not is_windows)
                self._patch_textfile(script_path, existing_host_bin, patched, is_executable=not is_windows)

        patch_script("qmake")
        if version >= Version("6.2.2"):
            patch_script("qtpaths")
        if version >= Version("6.5.0"):
            patch_script("qmake6")
            patch_script("qtpaths6")

    def patch_qtcore(self, target: TargetConfig) -> None:
        """patch to QtCore"""
        if target.os_name == "mac":
            lib_dir = self.prefix.joinpath("lib", "QtCore.framework")
            components = ["QtCore", "QtCore_debug"]
        elif target.os_name.startswith("linux"):
            lib_dir = self.prefix.joinpath("lib")
            components = ["libQt5Core.so"]
        elif target.os_name.startswith("windows"):
            lib_dir = self.prefix.joinpath("bin")
            components = ["Qt5Cored.dll", "Qt5Core.dll"]
        else:
            return
        for component in components:
            if lib_dir.joinpath(component).exists():
                qtcore_path = lib_dir.joinpath(component).resolve()
                self.logger.info("Patching {}".format(qtcore_path))
                newpath = bytes(str(self.prefix), "UTF-8")
                self._patch_binfile(qtcore_path, b"qt_prfxpath=", newpath)

    def make_qtconf(
        self, base_dir: str, qt_version: str, arch_dir: str, os_name: str = "", *, require_bin: bool = True
    ) -> None:
        """Prepare bin/qt.conf (and libexec/qt.conf on Unix), matching Qt Maintenance Tool."""
        content = _qt_conf_text(base_dir, qt_version)
        qt_dir = Path(base_dir, qt_version, arch_dir)
        bin_dir = qt_dir / "bin"
        if require_bin or bin_dir.is_dir():
            self._write(bin_dir / "qt.conf", content)
        if not os_name.startswith("windows"):
            libexec_dir = qt_dir / "libexec"
            if libexec_dir.is_dir():
                self._write(libexec_dir / "qt.conf", content)

    def make_qtenv2(self, base_dir: str, qt_version: str, arch_dir: str) -> None:
        """Prepare qtenv2.bat"""
        qt_dir = os.path.join(base_dir, qt_version, arch_dir)
        bin_dir = os.path.join(qt_dir, "bin")
        self._write(
            Path(bin_dir, "qtenv2.bat"),
            "@echo off\n"
            "echo Setting up environment for Qt usage...\n"
            f"set PATH={bin_dir};%PATH%\n"
            f"cd /D {qt_dir}\n"
            "echo Remember to call vcvarsall.bat to complete environment setup!\n",
        )

    def set_license(self, base_dir: str, qt_version: str, arch_dir: str) -> None:
        """Update qconfig.pri as OpenSource"""
        qconfig = Path(base_dir, qt_version, arch_dir, "mkspecs", "qconfig.pri")
        data, ending = _read_text(qconfig)
        data = re.sub(r"^QT_EDITION =.*$", "QT_EDITION = OpenSource", data, flags=re.MULTILINE)
        data = re.sub(r"^QT_LICHECK =.*$", "QT_LICHECK =", data, flags=re.MULTILINE)
        self._write(qconfig, data, ending=ending)

    def patch_target_qt_conf(
        self, base_dir: str, qt_version: str, arch_dir: str, os_name: str, desktop_arch_dir: str
    ) -> None:
        target_qt_conf = self.prefix / "bin" / "target_qt.conf"
        self.logger.info(f"Patching {target_qt_conf}")
        new_hostprefix = f"HostPrefix=../../{desktop_arch_dir}"
        new_targetprefix = "Prefix={}".format(str(Path(base_dir).joinpath(qt_version, arch_dir, "target")))
        new_hostdata = "HostData=../{}".format(arch_dir)
        new_host_lib_execs = "./bin" if os_name.startswith("windows") else "./libexec"
        host_prefix = Path(base_dir, qt_version, desktop_arch_dir)
        new_hostspec = f"HostSpec={_host_mkspec(os_name, desktop_arch_dir, host_prefix)}"
        old_target_prefix = re.compile(r"^Prefix=(?:" + UNPATCHED_TARGET_PATTERN.pattern + r")$", flags=re.MULTILINE)
        old_host_lib_execs = re.compile(r"^HostLibraryExecutables=[^\r\n]*$", flags=re.MULTILINE)
        # The whole line, so that a second run replaces the folder the first run wrote instead of adding another
        old_hostprefix = re.compile(r"^HostPrefix=\.\./\.\./[^\r\n]*$", flags=re.MULTILINE)
        old_hostdata = re.compile(r"^HostData=(?:target|\.\./[^\r\n]*)$", flags=re.MULTILINE)
        old_hostspec = re.compile(r"^HostSpec=[^\r\n]*$", flags=re.MULTILINE)

        self._patch_textfile(target_qt_conf, old_host_lib_execs, f"HostLibraryExecutables={new_host_lib_execs}")
        self._patch_textfile(target_qt_conf, old_target_prefix, new_targetprefix)
        self._patch_textfile(target_qt_conf, old_hostprefix, new_hostprefix)
        self._patch_textfile(target_qt_conf, old_hostdata, new_hostdata)
        self._patch_textfile(target_qt_conf, old_hostspec, new_hostspec)
        self.patch_target_qt_conf_doc_and_examples(base_dir, qt_version)

    def patch_target_qt_conf_doc_and_examples(self, base_dir: str, qt_version: str) -> None:
        """Names Docs/Qt-<version> and Examples/Qt-<version> in target_qt.conf when those folders
        exist, and the build's own doc and examples folders otherwise."""
        # Either the value Qt ships or the one this method wrote, so another value stays
        old_docs = re.compile(r"^Documentation=(?:doc|\.\./\.\./Docs/Qt-[^\r\n]*)$", flags=re.MULTILINE)
        old_examples = re.compile(r"^Examples=(?:examples|\.\./\.\./Examples/Qt-[^\r\n]*)$", flags=re.MULTILINE)
        has_docs = _documentation_folder(base_dir, qt_version).is_dir()
        has_examples = _examples_folder(base_dir, qt_version).is_dir()
        new_docs = f"Documentation=../../Docs/Qt-{qt_version}" if has_docs else "Documentation=doc"
        new_examples = f"Examples=../../Examples/Qt-{qt_version}" if has_examples else "Examples=examples"

        def transform(data: str) -> str:
            data = old_docs.sub(lambda _match: new_docs, data)
            return old_examples.sub(lambda _match: new_examples, data)

        self._patch_textfile_if_changed(self.prefix / "bin" / "target_qt.conf", transform)

    def patch_qdevice_file(self, base_dir: str, qt_version: str, arch_dir: str, os_name: str) -> None:
        """Qt 6.4.1+ specific, but it should not hurt anything if `mkspecs/qdevice.pri` does not exist"""
        qdevice = Path(base_dir) / qt_version / arch_dir / "mkspecs/qdevice.pri"
        if not qdevice.exists():
            return

        old_line = re.compile(r"^DEFAULT_ANDROID_NDK_HOST =[^\r\n]*$", flags=re.MULTILINE)
        new_line = f"DEFAULT_ANDROID_NDK_HOST = {_ndk_host_tag(os_name)}"
        self._patch_textfile(qdevice, old_line, new_line)

    @classmethod
    def patch_modules(cls, target: TargetConfig, base_path: Path, installed_desktop_arch_dir: Optional[str]) -> None:
        """Patch text metadata files (.pc, .la, .prl, .cmake, .pri) for add-on module installs."""
        logger = getLogger("aqt.updater")
        base_path = Path(os.path.abspath(base_path))
        version = Version(target.version)
        os_name = target.os_name
        version_dir = dir_for_version(version)
        arch_dir = QtRepoProperty.get_arch_dir_name(os_name, target.arch, version)
        prefix = base_path / version_dir / arch_dir
        if not prefix.is_dir():
            return
        try:
            updater = Updater(prefix, logger)
            is_cross = _is_cross_compiled(target) and version >= Version("6.0.0")
            desktop_arch_dir = installed_desktop_arch_dir if is_cross else None
            updater.patch_pkgconfig(os_name=os_name)
            updater.patch_libtool(os_name=os_name)
            updater.patch_prl()
            updater.patch_cmake_files(
                str(base_path),
                version_dir,
                os_name=os_name,
                desktop_arch_dir=desktop_arch_dir,
                is_cross_compiled=is_cross,
            )
            updater.patch_pri_files(
                str(base_path),
                version_dir,
                desktop_arch_dir=desktop_arch_dir,
                is_cross_compiled=is_cross,
            )
        except IOError as e:
            raise UpdaterError(f"Updater caused an IO error: {e}") from e

    @classmethod
    def update(cls, target: TargetConfig, base_path: Path, installed_desktop_arch_dir: Optional[str]) -> None:
        """
        Make Qt configuration files, qt.conf and qconfig.pri, and patch scripts,
        CMake files, pkg-config, libtool, .prl, .pri, and Qt5 binaries.

        :param installed_desktop_arch_dir:  This is the path to a desktop Qt installation, like `Qt/6.3.0/mingw_win64`.
                                            This may or may not contain an actual desktop Qt installation.
                                            If it does not, the Updater will patch files in a mobile Qt installation
                                            that point to this directory, and this installation will be non-functional
                                            until the user installs a desktop Qt in this directory.
        """
        logger = getLogger("aqt.updater")
        base_path = Path(os.path.abspath(base_path))
        arch = target.arch
        version = Version(target.version)
        os_name = target.os_name
        version_dir = dir_for_version(version)
        arch_dir = QtRepoProperty.get_arch_dir_name(os_name, arch, version)
        base_dir = str(base_path)
        try:
            prefix = base_path / version_dir / arch_dir
            updater = Updater(prefix, logger)
            if not _is_cross_compiled(target):  # desktop version
                updater.make_qtconf(base_dir, version_dir, arch_dir, os_name=os_name)
                if version < Version("6.0.0"):
                    updater.patch_qmake()
                updater.patch_pkgconfig(os_name=os_name)
                updater.patch_libtool(os_name=os_name)
                updater.patch_prl()
                updater.patch_cmake_files(base_dir, version_dir, os_name=os_name, is_cross_compiled=False)
                updater.patch_pri_files(base_dir, version_dir, is_cross_compiled=False)
                updater.patch_cmake_scripts(base_dir, os_name)
                updater.patch_qt_configure_module(os_name)
                if target.os_name.startswith("windows"):
                    updater.make_qtenv2(base_dir, version_dir, arch_dir)
                if version < Version("6.0.0"):
                    updater.set_license(base_dir, version_dir, arch_dir)
                if version < Version("5.14.0"):
                    updater.patch_qtcore(target)
            elif version in SimpleSpec(">=5.0,<6.0"):
                updater.patch_qmake()
                updater.set_license(base_dir, version_dir, arch_dir)
            else:  # qt6 mobile, wasm, or msvc-arm64
                if installed_desktop_arch_dir is not None:
                    desktop_arch_dir = installed_desktop_arch_dir
                else:
                    # Use MetadataFactory to check what the default architecture should be
                    meta = MetadataFactory(ArchiveId("qt", os_name, "desktop"))
                    desktop_arch_dir = meta.fetch_default_desktop_arch(version, is_msvc="msvc" in target.arch)

                updater.patch_qt_scripts(base_dir, version_dir, target.os_name, desktop_arch_dir, version)
                updater.patch_target_qt_conf(base_dir, version_dir, arch_dir, target.os_name, desktop_arch_dir)
                updater.patch_qdevice_file(base_dir, version_dir, arch_dir, target.os_name)
                updater.make_qtconf(base_dir, version_dir, arch_dir, os_name=os_name, require_bin=False)
                updater.patch_cmake_files(
                    base_dir,
                    version_dir,
                    os_name=os_name,
                    desktop_arch_dir=desktop_arch_dir,
                    is_cross_compiled=True,
                )
                updater.patch_pri_files(
                    base_dir,
                    version_dir,
                    desktop_arch_dir=desktop_arch_dir,
                    is_cross_compiled=True,
                )
                updater.patch_cmake_scripts(base_dir, os_name)
                updater.patch_qt_configure_module(os_name)
                updater.restore_unix_permissions(os_name)
                updater.patch_pkgconfig(os_name=os_name)
                updater.patch_libtool(os_name=os_name)
                updater.patch_prl()
        except IOError as e:
            raise UpdaterError(f"Updater caused an IO error: {e}") from e

    @classmethod
    def update_doc_example_paths(cls, base_path: Path, version_dir: str) -> None:
        """Points every build of a version, such as 6.12.0, at Docs/Qt-<version> and
        Examples/Qt-<version> when those folders exist, or back at the build's own doc and
        examples folders otherwise."""
        logger = getLogger("aqt.updater")
        base_path = Path(os.path.abspath(base_path))
        try:
            for build in sorted(base_path.joinpath(version_dir).glob("*")):
                if build.is_symlink() or not build.is_dir():
                    continue
                updater = Updater(build, logger)
                for conf in (build / "bin" / "qt.conf", build / "libexec" / "qt.conf"):
                    if conf.is_file():
                        updater._patch_textfile_if_changed(conf, lambda _old: _qt_conf_text(base_path, version_dir))
                target_qt_conf = build / "bin" / "target_qt.conf"
                if target_qt_conf.is_file():
                    updater.patch_target_qt_conf_doc_and_examples(str(base_path), version_dir)
        except IOError as e:
            raise UpdaterError(f"Updater caused an IO error: {e}") from e

    @classmethod
    def patch_kde(cls, src_dir: str) -> None:
        logger = logging.getLogger("aqt")
        PATCH_URL_BASE = "https://raw.githubusercontent.com/miurahr/kde-qt-patch/main/patches/"
        for p in Settings.kde_patches:
            logger.info("Apply patch: " + p)
            patchfile = patch.fromurl(PATCH_URL_BASE + p)
            patchfile.apply(strip=True, root=os.path.join(src_dir, "qtbase"))
