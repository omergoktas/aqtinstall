import pytest

from aqt.exceptions import CliInputError
from aqt.metadata import (
    MAC_DESKTOP_ARCH_DIR,
    OLDEST_QT,
    WIN_MSVC_DESKTOP_ARCH_DIR,
    ArchiveId,
    QtRepoProperty,
    Version,
    get_semantic_version,
    require_supported_qt,
)


@pytest.mark.parametrize(
    "input_version, is_preview, expected",
    [
        # Test cases for non-preview versions
        ("51212", False, Version("5.12.12")),
        ("600", False, Version("6.0.0")),
        ("6_7_3", False, Version("6.7.3")),
        ("6_7", False, Version("6.7.0")),
        # Test cases for preview versions
        ("51212", True, Version("5.1212-preview")),
        ("600", True, Version("6.0-preview")),
        ("6_7_3", True, Version("6.73-preview")),
        ("6_7", True, Version("6.7-preview")),
    ],
)
def test_get_semantic_version_valid(input_version, is_preview, expected):
    """
    Test the get_semantic_version function with valid inputs.

    Args:
        input_version (str): Input version string to be converted
        is_preview (bool): Flag indicating whether this is a preview version
        expected (Version): Expected semantic version output
    """
    result = get_semantic_version(input_version, is_preview)
    assert result == expected, (
        f"Failed for input '{input_version}' with is_preview={is_preview}. Expected '{expected}', but got '{result}'"
    )


@pytest.mark.parametrize(
    "invalid_input, is_preview",
    [
        ("", False),  # Empty string
        ("abc", False),  # Non-numeric input
        ("1_2_3_4", False),  # Too many underscores
        ("1_a_2", False),  # Non-numeric parts
        (None, False),  # None input
    ],
)
def test_get_semantic_version_returns_none(invalid_input, is_preview):
    """
    Test cases where the function should return None.
    """
    result = get_semantic_version(invalid_input, is_preview)
    assert result is None, f"Expected None for invalid input '{invalid_input}', but got '{result}'"


def test_get_semantic_version_raises_value_error():
    """
    Test the specific case that raises ValueError - single digit version.
    """
    with pytest.raises(ValueError, match="Invalid version string '1'"):
        get_semantic_version("1", False)


@pytest.mark.parametrize(
    "target, folder, version, expected",
    [
        # The folders of Qt 6.12's builds
        ("desktop", "macos", "6.12.0", ("mac", "clang_64")),
        ("desktop", "gcc_64", "6.12.0", ("linux", "linux_gcc_64")),
        ("desktop", "gcc_arm64", "6.12.0", ("linux_arm64", "linux_gcc_arm64")),
        ("desktop", "msvc2022_64", "6.12.0", ("windows", "win64_msvc2022_64")),
        ("desktop", "msvc2022_arm64", "6.12.0", ("windows_arm64", "win64_msvc2022_arm64")),
        ("desktop", "mingw_64", "6.12.0", ("windows", "win64_mingw")),
        ("desktop", "llvm-mingw_64", "6.12.0", ("windows", "win64_llvm_mingw")),
        ("android", "android_arm64_v8a", "6.12.0", ("all_os", "android_arm64_v8a")),
        ("android", "android_armv7", "6.12.0", ("all_os", "android_armv7")),
        ("android", "android_x86_64", "6.12.0", ("all_os", "android_x86_64")),
        ("android", "android_x86", "6.12.0", ("all_os", "android_x86")),
        ("ios", "ios_device", "6.12.0", ("mac", "ios_device")),
        ("ios", "ios_simulator_arm64", "6.12.0", ("mac", "ios_simulator_arm64")),
        ("ios", "ios_simulator_x86_64", "6.12.0", ("mac", "ios_simulator_x86_64")),
        ("wasm", "wasm_singlethread", "6.12.0", ("all_os", "wasm_singlethread")),
        ("wasm", "wasm_multithread", "6.12.0", ("all_os", "wasm_multithread")),
        # The folders of the oldest supported Qt, and of Qt versions whose folders differ from 6.12's
        ("desktop", "macos", "6.8.0", ("mac", "clang_64")),
        ("desktop", "gcc_64", "6.8.0", ("linux", "linux_gcc_64")),
        ("desktop", "mingw_64", "6.8.0", ("windows", "win64_mingw")),
        ("desktop", "llvm-mingw_64", "6.8.0", ("windows", "win64_llvm_mingw")),
        ("desktop", "msvc2022_64", "6.8.0", ("windows", "win64_msvc2022_64")),
        ("desktop", "msvc2022_arm64", "6.8.0", ("windows_arm64", "win64_msvc2022_arm64")),
        ("android", "android_armv7", "6.8.0", ("all_os", "android_armv7")),
        ("wasm", "wasm_multithread", "6.8.0", ("all_os", "wasm_multithread")),
        ("ios", "ios", "6.8.0", ("mac", "ios")),
        ("ios", "ios", "6.11.2", ("mac", "ios")),
        # Folders that no build of the target and version goes into
        ("desktop", "clang_64", "6.12.0", None),
        ("desktop", "clang_64", "6.8.0", None),
        ("desktop", "mingw_32", "6.8.0", None),
        ("desktop", "msvc2022", "6.8.0", None),
        ("desktop", "wasm_singlethread", "6.8.0", None),
        ("desktop", "wasm_multithread", "6.12.0", None),
        ("desktop", "android_arm64_v8a", "6.12.0", None),
        ("desktop", "ios", "6.12.0", None),
        ("desktop", "msvc22_64", "6.12.0", None),
        ("desktop", "unknown", "6.12.0", None),
        ("android", "android", "6.8.0", None),
        ("android", "gcc_arm64", "6.12.0", None),
        ("ios", "macos", "6.12.0", None),
        ("ios", "android_x86", "6.12.0", None),
        ("wasm", "gcc_64", "6.12.0", None),
        ("winrt", "msvc2022_64", "6.12.0", None),
        ("qt", "gcc_64", "6.12.0", None),
    ],
)
def test_get_host_and_arch(target, folder, version, expected):
    version = Version(version)
    assert QtRepoProperty.get_host_and_arch(target, folder, version) == expected
    if expected:
        # The names lead back to the folder
        assert QtRepoProperty.get_arch_dir_name(*expected, version) == folder


@pytest.mark.parametrize(
    "host, target, version, arches",
    [
        # What Qt's repository listed in November 2026
        ("windows", "desktop", "6.12.0", ["win64_mingw", "win64_llvm_mingw", "win64_msvc2022_64"]),
        ("windows_arm64", "desktop", "6.12.0", ["win64_msvc2022_arm64"]),
        ("linux", "desktop", "6.12.0", ["linux_gcc_64"]),
        ("linux_arm64", "desktop", "6.12.0", ["linux_gcc_arm64"]),
        ("mac", "desktop", "6.12.0", ["clang_64"]),
        ("windows", "desktop", "6.8.0", ["win64_llvm_mingw", "win64_mingw", "win64_msvc2022_64"]),
        ("all_os", "android", "6.12.0", ["android_armv7", "android_arm64_v8a", "android_x86_64", "android_x86"]),
        ("mac", "ios", "6.12.0", ["ios_device", "ios_simulator_arm64", "ios_simulator_x86_64"]),
        ("mac", "ios", "6.8.0", ["ios"]),
        ("all_os", "wasm", "6.12.0", ["wasm_singlethread", "wasm_multithread"]),
    ],
)
def test_get_host_and_arch_undoes_get_arch_dir_name(host, target, version, arches):
    version = Version(version)
    for arch in arches:
        folder = QtRepoProperty.get_arch_dir_name(host, arch, version)
        assert QtRepoProperty.get_host_and_arch(target, folder, version) == (host, arch)


def test_get_host_and_arch_takes_the_native_arm64_build():
    # Qt 6.8 and later install the ARM64 build cross compiled on an x64 machine into the folder of
    # the native one, so the folder names the native build
    version = Version("6.12.0")
    folder = QtRepoProperty.get_arch_dir_name("windows", "win64_msvc2022_arm64_cross_compiled", version)
    assert folder == "msvc2022_arm64"
    assert QtRepoProperty.get_host_and_arch("desktop", folder, version) == (
        "windows_arm64",
        "win64_msvc2022_arm64",
    )


@pytest.mark.parametrize(
    "host, arch, folder",
    [
        ("mac", "clang_64", MAC_DESKTOP_ARCH_DIR),
        ("linux", "linux_gcc_64", "gcc_64"),
        ("linux_arm64", "linux_gcc_arm64", "gcc_arm64"),
        ("windows", "win64_msvc2022_64", WIN_MSVC_DESKTOP_ARCH_DIR),
        ("windows", "win64_mingw", "mingw_64"),
        ("windows", "win64_llvm_mingw", "llvm-mingw_64"),
        ("all_os", "android_arm64_v8a", "android_arm64_v8a"),
        ("all_os", "wasm_singlethread", "wasm_singlethread"),
        ("mac", "ios", "ios"),
    ],
)
def test_get_arch_dir_name(host, arch, folder):
    for version in ("6.8.0", "6.12.0"):
        assert QtRepoProperty.get_arch_dir_name(host, arch, Version(version)) == folder


def test_desktop_arch_dirs():
    assert MAC_DESKTOP_ARCH_DIR == "macos"
    assert WIN_MSVC_DESKTOP_ARCH_DIR == "msvc2022_64"


@pytest.mark.parametrize("version", ["6.8.0", "6.8.3", "6.12.1", "7.0.0"])
def test_require_supported_qt_accepts(version):
    assert OLDEST_QT == Version("6.8.0")
    require_supported_qt(Version(version))


@pytest.mark.parametrize("version", ["6.7.3", "6.0.0", "5.15.2", "5.9.0"])
def test_require_supported_qt_refuses(version):
    with pytest.raises(CliInputError) as e:
        require_supported_qt(Version(version))
    assert e.type is CliInputError
    assert format(e.value) == f"This aqt installs Qt 6.8.0 and newer; Qt {version} is older than that."


@pytest.mark.parametrize("host", ["all_os", "linux", "mac", "windows"])
def test_android_lies_under_all_os_whichever_host_is_named(host):
    archive_id = ArchiveId("qt", host, "android")
    assert archive_id.to_url() == "online/qtsdkrepository/all_os/android/"
    assert archive_id.all_extensions(Version("6.12.1")) == ["arm64_v8a", "armv7", "x86", "x86_64"]
    assert archive_id.to_extension_folder("qtpdf", Version("6.8.3"), "683", "android_arm64_v8a") == (
        "online/qtsdkrepository/all_os/extensions/qtpdf/683/qt6_683_arm64_v8a/"
    )
