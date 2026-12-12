import re
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Dict, List, Optional

import pytest

from aqt.exceptions import CliInputError
from aqt.helper import Settings
from aqt.installer import Cli
from aqt.metadata import MetadataFactory, SimpleSpec, Version


def expected_help(actual, prefix=None):
    expected = "usage: aqt [-h] [-c CONFIG]"
    if prefix is not None:
        return actual.startswith(prefix + expected)
    return actual.startswith(expected)


def test_cli_help(capsys):
    cli = Cli()
    cli.run(["help"])
    out, err = capsys.readouterr()
    assert expected_help(out)


def _repository_listing(host: str, target: str) -> str:
    """The host's data file, plus a folder for Qt 6.12.0, since the data files list no Qt 6.8 or newer."""
    listing = (Path(__file__).parent / "data" / f"{host}-{target}.html").read_text("utf-8")
    return listing + '<a href="qt6_6120/">qt6_6120/</a>'


@pytest.mark.parametrize(
    "host, target, version_or_spec, expected_version, is_bad_spec",
    (
        ("windows", "desktop", "6.12.1", Version("6.12.1"), False),
        ("windows", "desktop", "6", Version("6.12.0"), False),
        ("windows", "desktop", "6.12", Version("6.12.0"), False),
        ("windows", "desktop", "6.14", None, False),
        ("windows", "desktop", "bad spec", None, True),
        ("windows", "android", "6", Version("6.12.0"), False),
    ),
)
def test_cli_determine_qt_version(
    monkeypatch, host, target, version_or_spec: str, expected_version: Version, is_bad_spec: bool
):
    _html = _repository_listing(host, target)
    monkeypatch.setattr(MetadataFactory, "fetch_http", lambda *args, **kwargs: _html)
    cli = Cli()
    cli._setup_settings()

    if is_bad_spec:
        with pytest.raises(CliInputError) as e:
            Cli._determine_qt_version(version_or_spec, host, target)
        assert e.type == CliInputError
        assert format(e.value) == f"Invalid version or SimpleSpec: '{version_or_spec}'\n" + SimpleSpec.usage()
    elif not expected_version:
        with pytest.raises(CliInputError) as e:
            Cli._determine_qt_version(version_or_spec, host, target)
        assert e.type == CliInputError
        expect_msg = f"No versions of Qt exist for spec={version_or_spec} with host={host}, target={target}"
        actual_msg = format(e.value)
        assert actual_msg == expect_msg
    else:
        ver = Cli._determine_qt_version(version_or_spec, host, target)
        assert ver == expected_version


def test_cli_determine_qt_version_refuses_qt_older_than_6_8():
    with pytest.raises(CliInputError) as e:
        Cli._determine_qt_version("6.7.3", "mac", "desktop")
    assert format(e.value) == "This aqt installs Qt 6.8.0 and newer; Qt 6.7.3 is older than that."


@pytest.mark.parametrize(
    "invalid_version",
    ("5.15", "five-dot-fifteen", "5", "5.5.5.5"),
)
def test_cli_invalid_version(capsys, invalid_version):
    """Checks that invalid version strings are handled properly"""

    # Ensure that invalid_version cannot be a semantic_version.Version
    with pytest.raises(ValueError):
        Version(invalid_version)

    cli = Cli()
    cli._setup_settings()

    matcher = re.compile(
        #  r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
        r"(.*\n)*"
        r"ERROR   :.*Invalid version: '" + invalid_version + r"'! Please use the form '6\.X\.Y'\.\n.*"
    )

    for cmd in (("list-qt", "mac", "desktop", "--arch", invalid_version),):
        cli = Cli()
        assert cli.run(cmd) == 1
        out, err = capsys.readouterr()
        sys.stdout.write(out)
        sys.stderr.write(err)
        assert matcher.match(err)


@pytest.mark.parametrize(
    "version, allow_latest, allow_empty, expect_ok",
    (
        ("1.2.3", False, False, True),
        ("1.2.", False, False, False),
        ("latest", True, False, True),
        ("latest", False, False, False),
        ("", False, True, True),
        ("", False, False, False),
        ("1.2.3-0-123", False, False, False),
    ),
)
def test_cli_validate_version(version: str, allow_latest: bool, allow_empty: bool, expect_ok: bool):
    if expect_ok:
        Cli._validate_version_str(version, allow_latest=allow_latest, allow_empty=allow_empty)
    else:
        with pytest.raises(CliInputError) as err:
            Cli._validate_version_str(version, allow_latest=allow_latest, allow_empty=allow_empty)
        assert err.type == CliInputError


def test_cli_check_mirror():
    cli = Cli()
    cli._setup_settings()
    assert cli._check_mirror(None)
    arg = ["install-qt", "linux", "desktop", "5.11.3", "-b", "https://download.qt.io/"]
    args = cli.parser.parse_args(arg)
    assert args.base == "https://download.qt.io/"
    assert cli._check_mirror(args.base)


@pytest.mark.parametrize(
    "arch, host, target, version, expect",
    (
        ("impossible_arch", "windows", "desktop", "6.2.0", "impossible_arch"),
        ("", "windows", "desktop", "6.2.0", None),
        (None, "windows", "desktop", "6.2.0", None),
        (None, "linux", "desktop", "6.8.0", "linux_gcc_64"),
        (None, "mac", "desktop", "6.2.0", "clang_64"),
        (None, "mac", "ios", "6.2.0", "ios"),
        (None, "mac", "android", "6.8.0", None),
        (None, "windows_arm64", "desktop", "6.8.0", "win64_msvc2022_arm64"),
        # SimpleSpec instead of Version
        ("impossible_arch", "windows", "desktop", "6.2", "impossible_arch"),
        ("", "windows", "desktop", "6.2", None),
        (None, "windows", "desktop", "6.2", None),
        (None, "linux", "desktop", "6.8", "linux_gcc_64"),
        (None, "mac", "desktop", "6.2", "clang_64"),
        (None, "mac", "ios", "6.2", "ios"),
        (None, "mac", "android", "6.2", None),
        (None, "windows_arm64", "desktop", "6.8", "win64_msvc2022_arm64"),
    ),
)
def test_set_arch(arch: Optional[str], host: str, target: str, version: str, expect: Optional[str]):
    if not expect:
        with pytest.raises(CliInputError) as e:
            Cli._set_arch(arch, host, target, version)
        assert e.type == CliInputError
        assert format(e.value) == "Please supply a target architecture."
        assert e.value.should_show_help is True
    else:
        assert Cli._set_arch(arch, host, target, version) == expect


@pytest.mark.parametrize(
    "cmd, expect_msg, should_show_help",
    (
        (
            "install-qt mac ios 6.2.0 --base not_a_url",
            "The `--base` option requires a url where the path `online/qtsdkrepository` exists.",
            True,
        ),
        (
            "install-qt mac ios 6.8.0 --noarchives",
            "When `--noarchives` is set, the `--modules` option is mandatory.",
            False,
        ),
        (
            "install-qt mac ios 6.8.0 --noarchives --archives",
            "When `--noarchives` is set, the `--modules` option is mandatory.",
            False,
        ),
        (
            "install-qt mac ios 6.8.0 --noarchives --archives --modules qtcharts",
            "Options `--archives` and `--noarchives` are mutually exclusive.",
            False,
        ),
    ),
)
def test_cli_input_errors(capsys, cmd, expect_msg, should_show_help):
    cli = Cli()
    cli._setup_settings()
    assert 1 == cli.run(cmd.split())
    out, err = capsys.readouterr()
    if should_show_help:
        assert expected_help(out)
    else:
        assert out == ""
    assert err.rstrip().endswith(expect_msg)


def test_cli_unexpected_error(monkeypatch, capsys):
    def _mocked_run(*args):
        raise RuntimeError("Some unexpected error")

    monkeypatch.setattr("aqt.installer.Cli.run_install_qt", _mocked_run)

    cli = Cli()
    cli._setup_settings()
    assert Cli.UNHANDLED_EXCEPTION_CODE == cli.run(["install-qt", "mac", "ios", "6.2.0"])
    out, err = capsys.readouterr()
    assert err.startswith("ERROR   : Some unexpected error")
    assert err.rstrip().endswith(
        "===========================PLEASE FILE A BUG REPORT===========================\n"
        "You have discovered a bug in aqt.\n"
        "Please file a bug report at https://github.com/omergoktas/aqtinstall/issues\n"
        "Please remember to include a copy of this program's output in your report."
    )


@pytest.mark.parametrize(
    "archive_dest, keep, temp_dir, expect, should_make_dir",
    (
        (None, False, "temp", "temp", False),
        (None, True, "temp", ".", False),
        ("my_archives", False, "temp", "my_archives", True),
        ("my_archives", True, "temp", "my_archives", True),
    ),
)
def test_cli_choose_archive_dest(
    monkeypatch, archive_dest: Optional[str], keep: bool, temp_dir: str, expect: str, should_make_dir: bool
):
    enclosed = {"made_dir": False}

    def mock_mkdir(*args, **kwargs):
        enclosed["made_dir"] = True

    monkeypatch.setattr("aqt.installer.Path.mkdir", mock_mkdir)

    assert Cli.choose_archive_dest(archive_dest, keep, temp_dir) == Path(expect)
    assert enclosed["made_dir"] == should_make_dir


@pytest.mark.parametrize(
    "host, target, arch, mocked_arches, existing_arch_dirs, expect",
    (
        (  # not installed
            "windows",
            "android",
            "android_armv7",
            ["win64_mingw99"],
            ["not_mingw"],
            {"instruct": "win64_mingw99", "use_dir": "mingw99_64"},
        ),
        (  # Alt Desktop Qt already installed
            "windows",
            "android",
            "android_armv7",
            ["win64_mingw99"],
            ["mingw128_32"],
            {"instruct": None, "use_dir": "mingw128_32"},
        ),
        (  # not installed
            "linux",
            "android",
            "android_armv7",
            [],
            ["gcc_32"],
            {"instruct": "gcc_64", "use_dir": "gcc_64"},
        ),
        (  # Desktop Qt already installed
            "linux",
            "android",
            "android_armv7",
            [],
            ["gcc_64"],
            {"instruct": None, "use_dir": "gcc_64"},
        ),
        (  # MSVC arm64: points to msvc2022_64
            "windows",
            "desktop",
            "win64_msvc2022_arm64",
            ["win64_mingw", "win64_msvc2022_64", "win64_msvc2022_arm64", "wasm_singlethread", "wasm_multithread"],
            ["mingw128_32"],
            {"instruct": "win64_msvc2022_64", "use_dir": "msvc2022_64"},
        ),
        (  # MSVC arm64 with correct target already installed
            "windows",
            "desktop",
            "win64_msvc2022_arm64",
            ["win64_mingw", "win64_msvc2022_64", "win64_msvc2022_arm64", "wasm_singlethread", "wasm_multithread"],
            ["msvc2022_64"],
            {"instruct": None, "use_dir": "msvc2022_64"},
        ),
    ),
)
def test_get_host_desktop_archdir(
    monkeypatch,
    capsys,
    host: str,
    target: str,
    arch: str,
    mocked_arches: List[str],
    existing_arch_dirs: List[str],
    expect: Dict[str, Optional[str]],
):
    monkeypatch.setattr(MetadataFactory, "fetch_arches", lambda *args: mocked_arches)
    monkeypatch.setattr(Cli, "run", lambda *args: 0)

    version = "6.12.1"
    cli = Cli()
    cli._setup_settings()

    with TemporaryDirectory() as temp_dir:
        base_dir = Path(temp_dir)
        for arch_dir in existing_arch_dirs:
            qmake = base_dir / version / arch_dir / f"bin/qmake{'.exe' if host == 'windows' else ''}"
            qmake.parent.mkdir(parents=True, exist_ok=True)
            qmake.write_text("exe file")

        host_arch_dir = cli._get_host_desktop_archdir(host, target, base_dir, Version(version), arch)

        assert host_arch_dir == expect["use_dir"], f"Expected: {expect['use_dir']}, Got: {host_arch_dir}"

        out, err = capsys.readouterr()
        err_lines = [line for line in err.strip().split("\n") if line]

        qmake = base_dir / version / str(expect["use_dir"]) / f"bin/qmake{'.exe' if host == 'windows' else ''}"
        if qmake.exists():
            assert any("Found installed" in line for line in err_lines), "Expected 'Found installed' message."
        elif expect["instruct"]:
            assert any("You can install" in line for line in err_lines), "Expected install instruction message."


@pytest.mark.parametrize("installed", (True, False))
def test_get_host_desktop_archdir_host_folder(monkeypatch, capsys, installed: bool):
    def no_server(*args, **kwargs):
        raise AssertionError("a server was asked for the default desktop Qt")

    monkeypatch.setattr(MetadataFactory, "fetch_default_desktop_arch", no_server)
    cli = Cli()
    cli._setup_settings()
    with TemporaryDirectory() as temp_dir:
        base_dir = Path(temp_dir)
        mingw_qmake = base_dir / "6.12.0" / "mingw_64" / "bin" / "qmake.exe"
        mingw_qmake.parent.mkdir(parents=True)
        mingw_qmake.write_text("exe file")
        if installed:
            msvc_qmake = base_dir / "6.12.0" / "msvc2022_arm64" / "bin" / "qmake.exe"
            msvc_qmake.parent.mkdir(parents=True)
            msvc_qmake.write_text("exe file")
        result = cli._get_host_desktop_archdir(
            "windows", "android", base_dir, Version("6.12.0"), "android_arm64_v8a", "msvc2022_arm64"
        )
    assert result == "msvc2022_arm64"
    err = capsys.readouterr()[1]
    if installed:
        assert "Using the desktop Qt at" in err
    else:
        assert "The desktop Qt that `--host-folder` names is not installed" in err


def test_get_host_desktop_archdir_host_folder_desktop(capsys):
    cli = Cli()
    cli._setup_settings()
    result = cli._get_host_desktop_archdir("linux", "desktop", Path("."), Version("6.12.0"), "linux_gcc_64", "gcc_64")
    assert result is None
    assert "Option `--host-folder` has no effect" in capsys.readouterr()[1]


@pytest.mark.parametrize(
    "extra, message",
    (
        (["--host-folder", "../msvc2022_arm64"], "takes the name of a Qt build's folder"),
        (["--host-folder", ".."], "takes the name of a Qt build's folder"),
    ),
)
def test_cli_install_qt_host_folder_errors(monkeypatch, capsys, extra: List[str], message: str):
    def no_download(*args, **kwargs):
        raise AssertionError("the install went on to download")

    monkeypatch.setattr("aqt.installer.QtArchives", no_download)
    cli = Cli()
    cli._setup_settings()
    assert cli.run(["install-qt", "android_arm64_v8a", "android", "6.12.0", *extra]) == 1
    assert message in capsys.readouterr()[1]


@pytest.mark.parametrize(
    "folder, target, expected",
    (
        ("macos", "desktop", ("mac", "desktop", "clang_64")),
        ("gcc_64", "desktop", ("linux", "desktop", "linux_gcc_64")),
        ("gcc_arm64", "desktop", ("linux_arm64", "desktop", "linux_gcc_arm64")),
        ("msvc2022_64", "desktop", ("windows", "desktop", "win64_msvc2022_64")),
        ("msvc2022_arm64", "desktop", ("windows_arm64", "desktop", "win64_msvc2022_arm64")),
        ("mingw_64", "desktop", ("windows", "desktop", "win64_mingw")),
        ("llvm-mingw_64", "desktop", ("windows", "desktop", "win64_llvm_mingw")),
        ("android_arm64_v8a", "android", ("all_os", "android", "android_arm64_v8a")),
        ("android_armv7", "android", ("all_os", "android", "android_armv7")),
        ("android_x86_64", "android", ("all_os", "android", "android_x86_64")),
        ("android_x86", "android", ("all_os", "android", "android_x86")),
        ("ios_device", "ios", ("mac", "ios", "ios_device")),
        ("ios_simulator_arm64", "ios", ("mac", "ios", "ios_simulator_arm64")),
    ),
)
def test_cli_install_qt_by_folder(monkeypatch, capsys, folder: str, target: str, expected):
    asked = []

    def stop(os_name, target, version, arch, **kwargs):
        asked.append((os_name, target, arch))
        raise CliInputError("stopped before downloading")

    monkeypatch.setattr("aqt.installer.QtArchives", stop)
    monkeypatch.setattr(Cli, "_get_host_desktop_archdir", lambda *args: None)
    cli = Cli()
    cli._setup_settings()
    assert cli.run(["install-qt", folder, target, "6.12.0", "-m", "qtimageformats"]) == 1
    assert asked == [expected]
    assert capsys.readouterr()[1].rstrip().endswith("stopped before downloading")
    assert cli.run(["install-qt", expected[0], target, "6.12.0", expected[2]]) == 1
    assert asked == [expected, expected]


@pytest.mark.parametrize(
    "cmd, expect_msg",
    (
        (
            "install-qt gcc_arm64 desktop 6.12.0 linux_gcc_arm64",
            "The Qt folder 'gcc_arm64' names the architecture already. "
            "Leave out 'linux_gcc_arm64', or give a host in place of the folder.",
        ),
        (
            "uninstall-qt gcc_arm64 desktop 6.12.0 linux_gcc_arm64",
            "The Qt folder 'gcc_arm64' names the architecture already. "
            "Leave out 'linux_gcc_arm64', or give a host in place of the folder.",
        ),
        (
            "install-qt gcc_arm64 desktop 6.12",
            "A Qt folder belongs to one version of Qt, so give the version in full, such as 6.12.0, in place of '6.12'.",
        ),
        (
            "install-qt gcc_arm64 android 6.12.0",
            "'gcc_arm64' is neither a host (linux, linux_arm64, mac, windows, windows_arm64, all_os) "
            "nor the folder of a Qt 6.12.0 build for the target android.",
        ),
        (
            "uninstall-qt android_x86 desktop 6.12.0",
            "'android_x86' is neither a host (linux, linux_arm64, mac, windows, windows_arm64, all_os) "
            "nor the folder of a Qt 6.12.0 build for the target desktop.",
        ),
        (
            "install-qt ios desktop 6.12.0",
            "'ios' is neither a host (linux, linux_arm64, mac, windows, windows_arm64, all_os) "
            "nor the folder of a Qt 6.12.0 build for the target desktop.",
        ),
        (
            "install-qt clang_64 desktop 6.12.0",
            "'clang_64' is neither a host (linux, linux_arm64, mac, windows, windows_arm64, all_os) "
            "nor the folder of a Qt 6.12.0 build for the target desktop.",
        ),
        (
            "install-qt lnux desktop 6.12.0",
            "'lnux' is neither a host (linux, linux_arm64, mac, windows, windows_arm64, all_os) "
            "nor the folder of a Qt 6.12.0 build for the target desktop.",
        ),
    ),
)
def test_cli_folder_errors(capsys, cmd: str, expect_msg: str):
    cli = Cli()
    cli._setup_settings()
    assert cli.run(cmd.split()) == 1
    out, err = capsys.readouterr()
    assert out == ""
    assert err.rstrip().endswith(expect_msg)


def test_cli_allow_missing_hash_lasts_one_command():
    cli = Cli()
    args = cli.parser.parse_args(["install-qt", "linux", "desktop", "6.12.0", "--UNSAFE-allow-missing-hash"])
    cli._setup_settings(args)
    assert Settings.allow_missing_hash

    # Never on by default, and never carried over to the next command
    args = cli.parser.parse_args(["install-qt", "linux", "desktop", "6.12.0"])
    cli._setup_settings(args)
    assert not Settings.allow_missing_hash
