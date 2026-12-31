import errno
import logging
import os
import re
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

from aqt.archives import TargetConfig
from aqt.exceptions import UpdaterError
from aqt.helper import Settings
from aqt.metadata import Version
from aqt.updater import Updater


@pytest.fixture(autouse=True)
def setup_settings():
    Settings.load_settings()


@pytest.mark.parametrize(
    "target_config, expected_err_pattern",
    (
        (
            TargetConfig("5.15.2", "winrt", "win64_msvc2019_winrt_x86", "windows"),
            re.compile(
                r"Updater caused an IO error: .*(?:No such file or directory|WinError 3)"
                # '.*' wildcard used to match path separators on windows/*nix
                r".*5\.15\.2.*winrt_x86_msvc2019.*bin.*qt.conf.*"
            ),
        ),
        (
            TargetConfig("5.15.2", "desktop", "win64_msvc2019_64", "windows"),
            re.compile(
                r"Updater caused an IO error: .*(?:No such file or directory|WinError 3)"
                # '.*' wildcard used to match path separators on windows/*nix
                r".*5\.15\.2.*msvc2019_64.*bin.*qt.conf.*"
            ),
        ),
    ),
)
def test_updater_update_license_io_error(monkeypatch, target_config: TargetConfig, expected_err_pattern: re.Pattern):
    """
    All of these tests will raise IOError when they attempt to patch the license file.
    """
    with pytest.raises(UpdaterError) as err:
        with TemporaryDirectory() as empty_dir:
            # Try to update a Qt installation that does not exist
            Updater.update(target_config, base_path=Path(empty_dir), installed_desktop_arch_dir=None)
    assert err.type == UpdaterError
    err_msg = format(err.value)
    assert expected_err_pattern.match(err_msg)


def test_patch_target_qt_conf_run_twice_leaves_the_file_as_the_first_run_left_it(tmp_path):
    """A module installed on top of a Qt build patches the same target_qt.conf a second time."""
    prefix = tmp_path / "6.12.0" / "android_arm64_v8a"
    (prefix / "bin").mkdir(parents=True)
    target_qt_conf = prefix / "bin" / "target_qt.conf"
    target_qt_conf.write_text(
        "[Paths]\nPrefix=/home/qt/work/install/target\nHostPrefix=../../\nHostData=target\nHostLibraryExecutables=./bin\n",
        "UTF-8",
    )
    updater = Updater(prefix, logging.getLogger(__name__))

    updater.patch_target_qt_conf(str(tmp_path), "6.12.0", "android_arm64_v8a", "linux", "gcc_arm64")
    after_first_run = target_qt_conf.read_text("UTF-8")
    updater.patch_target_qt_conf(str(tmp_path), "6.12.0", "android_arm64_v8a", "linux", "gcc_arm64")

    assert after_first_run == (
        "[Paths]\n"
        f"Prefix={tmp_path / '6.12.0' / 'android_arm64_v8a' / 'target'}\n"
        "HostPrefix=../../gcc_arm64\n"
        "HostData=../android_arm64_v8a\n"
        "HostLibraryExecutables=./libexec\n"
    )
    assert target_qt_conf.read_text("UTF-8") == after_first_run


@pytest.mark.parametrize(
    "os_name, desktop_arch_dir, expected_host_spec, expected_lib_execs",
    [
        ("linux", "gcc_64", "linux-g++", "./libexec"),
        ("linux_arm64", "gcc_arm64", "linux-g++", "./libexec"),
        ("mac", "macos", "macx-clang", "./libexec"),
        ("windows", "msvc2022_64", "win32-msvc", "./bin"),
        ("windows_arm64", "msvc2022_arm64", "win32-arm64-msvc", "./bin"),
        ("windows", "mingw_64", "win32-g++", "./bin"),
        ("windows", "llvm-mingw_64", "win32-clang-g++", "./bin"),
    ],
)
def test_patch_target_qt_conf_patches_hostspec_docs_and_examples(
    tmp_path, os_name, desktop_arch_dir, expected_host_spec, expected_lib_execs
):
    prefix = tmp_path / "6.12.1" / "android_arm64_v8a"
    (prefix / "bin").mkdir(parents=True)
    target_qt_conf = prefix / "bin" / "target_qt.conf"
    target_qt_conf.write_text(
        "[DevicePaths]\n"
        "Prefix=/usr/local/Qt-6.12.1\n"
        "[Paths]\n"
        "Prefix=../\n"
        "Documentation=doc\n"
        "Examples=examples\n"
        "HostPrefix=../../\n"
        "HostLibraryExecutables=./libexec\n"
        "HostData=target\n"
        "TargetSpec=android-clang\n"
        "HostSpec=macx-clang\n",
        "UTF-8",
    )
    updater = Updater(prefix, logging.getLogger(__name__))
    # Without Docs/Qt-6.12.1 or Examples/Qt-6.12.1, Qt's own doc and examples stay.
    updater.patch_target_qt_conf(str(tmp_path), "6.12.1", "android_arm64_v8a", os_name, desktop_arch_dir)
    first = target_qt_conf.read_text("UTF-8")
    updater.patch_target_qt_conf(str(tmp_path), "6.12.1", "android_arm64_v8a", os_name, desktop_arch_dir)

    assert first == (
        "[DevicePaths]\n"
        "Prefix=/usr/local/Qt-6.12.1\n"
        "[Paths]\n"
        "Prefix=../\n"
        "Documentation=doc\n"
        "Examples=examples\n"
        f"HostPrefix=../../{desktop_arch_dir}\n"
        f"HostLibraryExecutables={expected_lib_execs}\n"
        "HostData=../android_arm64_v8a\n"
        "TargetSpec=android-clang\n"
        f"HostSpec={expected_host_spec}\n"
    )
    assert target_qt_conf.read_text("UTF-8") == first

    # Once Docs/Qt-6.12.1 and Examples/Qt-6.12.1 exist, target_qt.conf points at them.
    (tmp_path / "Docs" / "Qt-6.12.1").mkdir(parents=True)
    (tmp_path / "Examples" / "Qt-6.12.1").mkdir(parents=True)
    updater.patch_target_qt_conf(str(tmp_path), "6.12.1", "android_arm64_v8a", os_name, desktop_arch_dir)
    assert "Documentation=../../Docs/Qt-6.12.1\n" in target_qt_conf.read_text("UTF-8")
    assert "Examples=../../Examples/Qt-6.12.1\n" in target_qt_conf.read_text("UTF-8")


def test_patch_target_qt_conf_reads_host_mkspec_from_host_info(tmp_path):
    host_info = tmp_path / "6.12.1" / "custom_host" / "lib" / "cmake" / "Qt6HostInfo" / "Qt6HostInfoConfig.cmake"
    host_info.parent.mkdir(parents=True)
    host_info.write_text('set(QT6_HOST_INFO_QMAKE_MKSPEC "win32-arm64-msvc")\n', "UTF-8")

    prefix = tmp_path / "6.12.1" / "android_arm64_v8a"
    (prefix / "bin").mkdir(parents=True)
    target_qt_conf = prefix / "bin" / "target_qt.conf"
    target_qt_conf.write_text(
        "[Paths]\nPrefix=../\nHostPrefix=../../\nHostLibraryExecutables=./libexec\nHostData=target\nHostSpec=macx-clang\n",
        "UTF-8",
    )
    updater = Updater(prefix, logging.getLogger(__name__))
    updater.patch_target_qt_conf(str(tmp_path), "6.12.1", "android_arm64_v8a", "windows_arm64", "custom_host")
    assert "HostSpec=win32-arm64-msvc\n" in target_qt_conf.read_text("UTF-8")


def test_make_qtconf_writes_bin_and_libexec_with_conditional_docs_and_examples(tmp_path):
    prefix = tmp_path / "6.12.1" / "macos"
    (prefix / "bin").mkdir(parents=True)
    (prefix / "libexec").mkdir(parents=True)
    updater = Updater(prefix, logging.getLogger(__name__))

    updater.make_qtconf(str(tmp_path), "6.12.1", "macos", os_name="mac")

    expected = "[Paths]\nPrefix=..\n"
    assert (prefix / "bin" / "qt.conf").read_text("UTF-8") == expected
    assert (prefix / "libexec" / "qt.conf").read_text("UTF-8") == expected

    (tmp_path / "Docs" / "Qt-6.12.1").mkdir(parents=True)
    Updater.update_doc_example_paths(tmp_path, "6.12.1")
    expected_with_docs = "[Paths]\nPrefix=..\nDocumentation=../../Docs/Qt-6.12.1\n"
    assert (prefix / "bin" / "qt.conf").read_text("UTF-8") == expected_with_docs
    assert (prefix / "libexec" / "qt.conf").read_text("UTF-8") == expected_with_docs

    (tmp_path / "Examples" / "Qt-6.12.1").mkdir(parents=True)
    Updater.update_doc_example_paths(tmp_path, "6.12.1")
    expected_both = "[Paths]\nPrefix=..\nExamples=../../Examples/Qt-6.12.1\nDocumentation=../../Docs/Qt-6.12.1\n"
    assert (prefix / "bin" / "qt.conf").read_text("UTF-8") == expected_both
    assert (prefix / "libexec" / "qt.conf").read_text("UTF-8") == expected_both

    # Removing Docs reverts qt.conf back cleanly.
    (tmp_path / "Docs" / "Qt-6.12.1").rmdir()
    Updater.update_doc_example_paths(tmp_path, "6.12.1")
    expected_examples_only = "[Paths]\nPrefix=..\nExamples=../../Examples/Qt-6.12.1\n"
    assert (prefix / "bin" / "qt.conf").read_text("UTF-8") == expected_examples_only
    assert (prefix / "libexec" / "qt.conf").read_text("UTF-8") == expected_examples_only


def test_make_qtconf_skips_libexec_on_windows(tmp_path):
    prefix = tmp_path / "6.12.1" / "msvc2022_64"
    (prefix / "bin").mkdir(parents=True)
    (prefix / "libexec").mkdir(parents=True)
    updater = Updater(prefix, logging.getLogger(__name__))

    updater.make_qtconf(str(tmp_path), "6.12.1", "msvc2022_64", os_name="windows")

    assert (prefix / "bin" / "qt.conf").is_file()
    assert not (prefix / "libexec" / "qt.conf").exists()


def test_patch_cmake_files_cross_compiled_and_idempotent(tmp_path):
    prefix = tmp_path / "6.12.1" / "android_arm64_v8a"
    qt6_cmake = prefix / "lib" / "cmake" / "Qt6"
    bi_cmake = prefix / "lib" / "cmake" / "Qt6BuildInternals"
    qt6_cmake.mkdir(parents=True)
    bi_cmake.mkdir(parents=True)

    deps = qt6_cmake / "Qt6Dependencies.cmake"
    deps.write_text(
        'set(__qt_platform_initial_qt_host_path "/Users/qt/work/install")\n'
        'set(__qt_platform_initial_qt_host_path_cmake_dir "/Users/qt/work/install/lib/cmake")\n',
        "UTF-8",
    )
    toolchain = qt6_cmake / "qt.toolchain.cmake"
    toolchain.write_text('set(QT_HOST_PATH "/home/qt/work/install")\n', "UTF-8")
    rpath = qt6_cmake / "QtRpathHelpers.cmake"
    rpath_orig = "# comment mentioning /Users/qt/work/install/lib stays untouched\n"
    rpath.write_text(rpath_orig, "UTF-8")
    bi = bi_cmake / "QtBuildInternalsExtra.cmake"
    bi.write_text(
        'set(qtbi_orig_prefix "/usr/local/Qt-6.12.1")\n'
        'set(qtbi_orig_staging_prefix "/Users/qt/work/install/target")\n'
        'set(QT_SOURCE_TREE "/Users/qt/work/qt/qtbase" CACHE PATH "")\n',
        "UTF-8",
    )

    updater = Updater(prefix, logging.getLogger(__name__))
    updater.patch_cmake_files(str(tmp_path), "6.12.1", "mac", "macos", is_cross_compiled=True)

    base_posix = tmp_path.as_posix().replace("\\", "/")
    host_posix = f"{base_posix}/6.12.1/macos"
    prefix_posix = f"{base_posix}/6.12.1/android_arm64_v8a"
    assert deps.read_text("UTF-8") == (
        f'set(__qt_platform_initial_qt_host_path "{host_posix}")\n'
        f'set(__qt_platform_initial_qt_host_path_cmake_dir "{host_posix}/lib/cmake")\n'
    )
    assert toolchain.read_text("UTF-8") == f'set(QT_HOST_PATH "{host_posix}")\n'
    assert rpath.read_text("UTF-8") == rpath_orig
    assert bi.read_text("UTF-8") == (
        f'set(qtbi_orig_prefix "{base_posix}")\n'
        f'set(qtbi_orig_staging_prefix "{prefix_posix}")\n'
        'set(QT_SOURCE_TREE "/Users/qt/work/qt/qtbase" CACHE PATH "")\n'
    )

    # Re-patching with a different host folder updates Qt6Dependencies.cmake and qt.toolchain.cmake cleanly.
    updater.patch_cmake_files(str(tmp_path), "6.12.1", "linux", "gcc_arm64", is_cross_compiled=True)
    host2_posix = f"{base_posix}/6.12.1/gcc_arm64"
    assert deps.read_text("UTF-8") == (
        f'set(__qt_platform_initial_qt_host_path "{host2_posix}")\n'
        f'set(__qt_platform_initial_qt_host_path_cmake_dir "{host2_posix}/lib/cmake")\n'
    )
    assert toolchain.read_text("UTF-8") == f'set(QT_HOST_PATH "{host2_posix}")\n'


def test_patch_cmake_files_desktop_and_addon_modules(tmp_path):
    prefix = tmp_path / "6.12.1" / "msvc2022_arm64"
    bi_cmake = prefix / "lib" / "cmake" / "Qt6BuildInternals"
    addon_cmake = prefix / "lib" / "cmake" / "Qt6ShaderTools"
    pc_dir = prefix / "lib" / "pkgconfig"
    bi_cmake.mkdir(parents=True)
    addon_cmake.mkdir(parents=True)
    pc_dir.mkdir(parents=True)

    bi = bi_cmake / "QtBuildInternalsExtra.cmake"
    bi.write_text(
        'set(qtbi_orig_prefix "/Users/qt/work/install")\nset(QT_SOURCE_TREE "C:/Users/qt/work/qt/qtbase" CACHE PATH "")\n',
        "UTF-8",
    )
    addon = addon_cmake / "Qt6ShaderToolsTargets.cmake"
    addon.write_text('set(EXTRA_DIR "C:/Users/qt/work/install/lib")\n', "UTF-8")
    pc = pc_dir / "Qt6ShaderTools.pc"
    pc.write_text("prefix=/Users/qt/work/install\nLibs: -Lc:/Users/qt/work/install/lib\n", "UTF-8")

    # Works even when bin/ does not exist (as in --noarchives addon-only installs).
    Updater.patch_modules(TargetConfig("6.12.1", "desktop", "win64_msvc2022_arm64", "windows_arm64"), tmp_path, None)

    prefix_posix = prefix.as_posix().replace("\\", "/")
    assert bi.read_text("UTF-8") == (
        f'set(qtbi_orig_prefix "{prefix_posix}")\nset(QT_SOURCE_TREE "C:/Users/qt/work/qt/qtbase" CACHE PATH "")\n'
    )
    assert addon.read_text("UTF-8") == f'set(EXTRA_DIR "{prefix_posix}/lib")\n'
    assert pc.read_text("UTF-8") == f"prefix={prefix_posix}\nLibs: -L{prefix_posix}/lib\n"


def test_patch_prl_nested_frameworks_and_windows_paths(tmp_path):
    prefix = tmp_path / "6.12.1" / "macos"
    fw_res = prefix / "lib" / "QtCore.framework" / "Versions" / "A" / "Resources"
    plugin_dir = prefix / "plugins" / "platforms"
    fw_res.mkdir(parents=True)
    plugin_dir.mkdir(parents=True)

    fw_prl = fw_res / "QtCore.prl"
    fw_prl.write_text("QMAKE_PRL_LIBS = -F/Users/qt/work/install/lib -LC:/Users/qt/work/install/lib\n", "UTF-8")
    plug_prl = plugin_dir / "libqcocoa.prl"
    plug_prl.write_text("QMAKE_PRL_LIBS = /home/qt/work/install/lib/libQt6Core.a\n", "UTF-8")

    updater = Updater(prefix, logging.getLogger(__name__))
    updater.patch_prl()

    assert fw_prl.read_text("UTF-8") == "QMAKE_PRL_LIBS = -F$$[QT_INSTALL_LIBS] -L$$[QT_INSTALL_LIBS]\n"
    assert plug_prl.read_text("UTF-8") == "QMAKE_PRL_LIBS = $$[QT_INSTALL_LIBS]/libQt6Core.a\n"


@pytest.mark.parametrize(
    "os_name, script_rel, orig_line, expected_cmake",
    [
        (
            "mac",
            "bin/qt-cmake",
            'original_cmake_path="/Applications/CMake.app/Contents/bin/cmake"\n',
            "{base}/Tools/CMake/CMake.app/Contents/bin/cmake",
        ),
        (
            "linux",
            "libexec/qt-cmake-private",
            'original_cmake_path="/opt/cmake-4.3.2/bin/cmake"\n',
            "{base}/Tools/CMake/bin/cmake",
        ),
        (
            "windows",
            "bin/qt-cmake.bat",
            "set cmake_path=C:/CMake/bin/cmake.exe\n",
            r"{win_base}\Tools\CMake_64\bin\cmake.exe",
        ),
    ],
)
def test_patch_cmake_scripts(tmp_path, os_name, script_rel, orig_line, expected_cmake):
    prefix = tmp_path / "6.12.1" / "arch"
    script = prefix / script_rel
    script.parent.mkdir(parents=True)
    script.write_text(orig_line, "UTF-8")

    updater = Updater(prefix, logging.getLogger(__name__))
    updater.patch_cmake_scripts(str(tmp_path), os_name)

    base = str(tmp_path).replace("\\", "/").rstrip("/")
    win_base = str(tmp_path).replace("/", "\\").rstrip("\\")
    expected = expected_cmake.format(base=base, win_base=win_base)
    assert expected in script.read_text("UTF-8")


def test_patch_qt_configure_module_fixes_windows_backslashes(tmp_path):
    prefix = tmp_path / "6.12.1" / "android_armv7"
    script = prefix / "bin" / "qt-configure-module"
    script.parent.mkdir(parents=True)
    script.write_text(
        'args="$script_dir_path/..\\lib\\cmake\\Qt6/QtWriteArgsFile.cmake"\n'
        'proc="$script_dir_path/..\\lib\\cmake\\Qt6/QtProcessConfigureArgs.cmake"\n',
        "UTF-8",
    )

    updater = Updater(prefix, logging.getLogger(__name__))
    updater.patch_qt_configure_module("linux")

    assert script.read_text("UTF-8") == (
        'args="$script_dir_path/../lib/cmake/Qt6/QtWriteArgsFile.cmake"\n'
        'proc="$script_dir_path/../lib/cmake/Qt6/QtProcessConfigureArgs.cmake"\n'
    )


@pytest.mark.skipif(sys.platform == "win32", reason="Unix execute bits apply to POSIX hosts")
def test_restore_unix_permissions_sets_executable_bit(tmp_path):
    prefix = tmp_path / "6.12.1" / "android_armv7"
    gradlew = prefix / "src" / "3rdparty" / "gradle" / "gradlew"
    qt_cmake = prefix / "bin" / "qt-cmake"
    gradlew.parent.mkdir(parents=True)
    qt_cmake.parent.mkdir(parents=True)
    gradlew.write_text("#!/bin/sh\n", "UTF-8")
    qt_cmake.write_text("#!/bin/sh\n", "UTF-8")
    gradlew.chmod(0o644)
    qt_cmake.chmod(0o644)

    updater = Updater(prefix, logging.getLogger(__name__))
    updater.restore_unix_permissions("mac")

    assert os.access(gradlew, os.X_OK)
    assert os.access(qt_cmake, os.X_OK)


def test_patch_qt_scripts_windows_drive_letter_no_double_prefix(tmp_path):
    prefix = tmp_path / "6.12.1" / "msvc2022_arm64"
    (prefix / "bin").mkdir(parents=True)
    for name in ("host-qmake.bat", "host-qmake6.bat", "host-qtpaths.bat", "host-qtpaths6.bat"):
        (prefix / "bin" / name).write_text(
            f"@echo off\nC:\\Users\\qt\\work\\install\\bin\\{name.removeprefix('host-')}\n",
            "UTF-8",
        )

    updater = Updater(prefix, logging.getLogger(__name__))
    updater.patch_qt_scripts(r"C:\Qt", "6.12.1", "windows", "msvc2022_64", Version("6.12.1"))

    assert (prefix / "bin" / "host-qmake.bat").read_text("UTF-8") == (
        "@echo off\nC:\\Qt\\6.12.1\\msvc2022_64\\bin\\qmake.bat\n"
    )

    # Re-patching with a different host folder replaces the earlier desktop folder cleanly.
    updater.patch_qt_scripts(r"C:\Qt", "6.12.1", "windows", "msvc2022_arm64", Version("6.12.1"))
    assert (prefix / "bin" / "host-qmake.bat").read_text("UTF-8") == (
        "@echo off\nC:\\Qt\\6.12.1\\msvc2022_arm64\\bin\\qmake.bat\n"
    )


@pytest.mark.parametrize(
    "os_name, expected_tag",
    [
        ("mac", "darwin-x86_64"),
        ("linux", "linux-x86_64"),
        ("linux_arm64", "linux-x86_64"),
        ("windows", "windows-x86_64"),
        ("windows_arm64", "windows-x86_64"),
    ],
)
def test_patch_qdevice_file_handles_arm64_host_names(tmp_path, os_name, expected_tag):
    prefix = tmp_path / "6.12.1" / "android_arm64_v8a"
    qdevice = prefix / "mkspecs" / "qdevice.pri"
    qdevice.parent.mkdir(parents=True)
    qdevice.write_text("DEFAULT_ANDROID_NDK_HOST = darwin-x86_64\n", "UTF-8")

    updater = Updater(prefix, logging.getLogger(__name__))
    updater.patch_qdevice_file(str(tmp_path), "6.12.1", "android_arm64_v8a", os_name)

    assert qdevice.read_text("UTF-8") == f"DEFAULT_ANDROID_NDK_HOST = {expected_tag}\n"


def test_desktop_qt6_skips_binary_qmake_patch(monkeypatch, tmp_path):
    prefix = tmp_path / "6.12.1" / "macos"
    (prefix / "bin").mkdir(parents=True)

    def unexpected(self):
        pytest.fail("Qt 6 desktop must not binary-patch qmake")

    monkeypatch.setattr(Updater, "patch_qmake", unexpected)
    Updater.update(TargetConfig("6.12.1", "desktop", "clang_64", "mac"), tmp_path, None)
    assert (prefix / "bin" / "qt.conf").is_file()


def test_updater_resolves_relative_base_path_to_absolute(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    prefix = tmp_path / "qt" / "6.12.1" / "gcc_64"
    (prefix / "bin").mkdir(parents=True)
    pc = prefix / "lib" / "pkgconfig" / "Qt6Core.pc"
    pc.parent.mkdir(parents=True)
    pc.write_text("prefix=/home/qt/work/install\n", "UTF-8")

    Updater.update(TargetConfig("6.12.1", "desktop", "linux_gcc_64", "linux"), Path("qt"), None)

    expected = (Path(os.path.abspath("qt")) / "6.12.1" / "gcc_64").as_posix().replace("\\", "/")
    assert pc.read_text("UTF-8") == f"prefix={expected}\n"


@pytest.mark.parametrize("ending", ("\n", "\r\n"))
def test_patching_keeps_each_files_line_endings(tmp_path, ending):
    prefix = tmp_path / "6.12.1" / "android_arm64_v8a"
    (prefix / "lib").mkdir(parents=True)
    (prefix / "bin").mkdir()
    (prefix / "mkspecs").mkdir()
    prl = prefix / "lib" / "libQt6Core.prl"
    prl.write_bytes(f"QMAKE_PRL_BUILD_DIR = x{ending}QMAKE_PRL_LIBS = /home/qt/work/install/lib/libz.a{ending}".encode())
    target_qt_conf = prefix / "bin" / "target_qt.conf"
    target_qt_conf.write_bytes(f"[Paths]{ending}Prefix=../{ending}HostSpec=macx-clang{ending}".encode())
    qconfig = prefix / "mkspecs" / "qconfig.pri"
    qconfig.write_bytes(f"QT_EDITION = Enterprise{ending}QT_LICHECK = licheck{ending}".encode())

    updater = Updater(prefix, logging.getLogger(__name__))
    updater.patch_prl()
    updater.patch_target_qt_conf(str(tmp_path), "6.12.1", "android_arm64_v8a", "linux", "gcc_64")
    updater.set_license(str(tmp_path), "6.12.1", "android_arm64_v8a")

    assert prl.read_bytes() == (
        f"QMAKE_PRL_BUILD_DIR = x{ending}QMAKE_PRL_LIBS = $$[QT_INSTALL_LIBS]/libz.a{ending}".encode()
    )
    patched = target_qt_conf.read_bytes()
    assert f"HostSpec=linux-g++{ending}".encode() in patched
    assert patched.count(b"\n") == patched.count(ending.encode())
    assert qconfig.read_bytes() == f"QT_EDITION = OpenSource{ending}QT_LICHECK ={ending}".encode()


def test_a_file_the_updater_writes_is_the_old_one_or_the_new_one(monkeypatch, tmp_path):
    script = tmp_path / "6.12.1" / "macos" / "bin" / "qmake"
    script.parent.mkdir(parents=True)
    script.write_bytes(b"old\r\n" * 3)
    script.chmod(0o755)
    updater = Updater(tmp_path / "6.12.1" / "macos", logging.getLogger(__name__))

    def fails_with(error):
        def replace_file(*args):
            raise error

        return replace_file

    with monkeypatch.context() as patched, pytest.raises(KeyboardInterrupt):
        patched.setattr("aqt.updater.replace_file", fails_with(KeyboardInterrupt()))
        updater._patch_textfile(script, "old", "new")
    assert script.read_bytes() == b"old\r\n" * 3
    # A Qt on another disk than the output folder is written in place
    with monkeypatch.context() as patched:
        patched.setattr("aqt.updater.replace_file", fails_with(OSError(errno.EXDEV, "Cross-device link")))
        updater._patch_textfile(script, "old", "older")
    updater._patch_textfile(script, "older", "new")
    assert script.read_bytes() == b"new\r\n" * 3
    assert sys.platform == "win32" or script.stat().st_mode & 0o777 == 0o755
    assert list((tmp_path / ".aqtinstall").iterdir()) == []
