import hashlib
import json
import os
import re
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import List, Optional, Set, Union

import pytest

import aqt.metadata
from aqt.exceptions import (
    AqtException,
    ArchiveConnectionError,
    ArchiveDownloadError,
    ArchiveListError,
    CliInputError,
    EmptyMetadata,
)
from aqt.helper import Settings
from aqt.installer import Cli
from aqt.metadata import (
    KNOWN_EXTENSIONS,
    OLDEST_QT,
    ArchiveId,
    MetadataFactory,
    QtRepoProperty,
    SimpleSpec,
    Version,
    Versions,
    show_list,
    suggested_follow_up,
)

ModulesQuery = MetadataFactory.ModulesQuery
DocQuery = MetadataFactory.DocQuery

Settings.load_settings()

DATA_DIR = Path(__file__).parent / "data"


@pytest.mark.parametrize(
    "arch, version, expect",
    (
        ("wasm_singlethread", Version("6.8.0"), "wasm_singlethread"),
        ("wasm_multithread", Version("6.12.0"), "wasm_multithread"),
        ("mingw", Version("6.8.0"), ""),
        ("linux_gcc_64", Version("6.12.0"), ""),
        ("android_fake", Version("6.8.0"), ""),
        ("android_x86", Version("6.8.0"), "x86"),
        ("android_x86", Version("6.13.1"), "x86"),
        ("ios", Version("6.11.0"), ""),
        ("ios_simulator_arm64", Version("6.12.0"), "simulator_arm64"),
        ("win64_mingw", Version("6.10.1"), ""),
        ("win64_mingw", Version("6.11.0"), "mingw"),
        ("win64_msvc2022_arm64_cross_compiled", Version("6.12.0"), "msvc2022_arm64_cross_compiled"),
    ),
)
def test_list_extension_for_arch(arch: str, version: Version, expect: str):
    ext = QtRepoProperty.extension_for_arch(arch, version)
    assert ext == expect


@pytest.mark.parametrize(
    "init_data, expect_str, expect_fmt, expect_flat, expect_last, expect_bool",
    (
        (
            [
                (1, [Version("1.1.1"), Version("1.1.2")]),
                (2, [Version("1.2.1"), Version("1.2.2")]),
            ],
            "[[Version('1.1.1'), Version('1.1.2')], [Version('1.2.1'), Version('1.2.2')]]",
            "1.1.1 1.1.2\n1.2.1 1.2.2",
            [Version("1.1.1"), Version("1.1.2"), Version("1.2.1"), Version("1.2.2")],
            Version("1.2.2"),
            True,
        ),
        (
            [],
            "[]",
            "",
            [],
            None,
            False,
        ),
        (
            Version("1.2.3"),
            "[[Version('1.2.3')]]",
            "1.2.3",
            [Version("1.2.3")],
            Version("1.2.3"),
            True,
        ),
    ),
)
def test_versions(init_data, expect_str, expect_fmt, expect_flat, expect_last, expect_bool):
    versions = Versions(init_data)
    assert str(versions) == expect_str
    assert format(versions) == expect_fmt
    assert format(versions, "s") == expect_str
    assert versions.flattened() == expect_flat
    assert versions.latest() == expect_last
    assert bool(versions) == expect_bool

    with pytest.raises(TypeError) as pytest_wrapped_e:
        format(versions, "x")
    assert pytest_wrapped_e.type is TypeError


@pytest.fixture
def spec_regex():
    return re.compile(r"^(\d+\.\d+)")


def supported_rows(rows: List[str]) -> List[str]:
    """The rows of a version listing, with the versions older than the oldest supported Qt left out."""
    kept = [" ".join(ver for ver in row.split(" ") if Version(ver) >= OLDEST_QT) for row in rows]
    return [row for row in kept if row]


@pytest.mark.parametrize(
    "os_name,target,in_file,expect_out_file",
    [
        ("windows", "android", "windows-android.html", "windows-android-expect.json"),
        ("windows", "desktop", "windows-desktop.html", "windows-desktop-expect.json"),
        ("windows", "desktop", "windows-desktop-6121.html", "windows-desktop-6121-expect.json"),
        ("linux", "android", "linux-android.html", "linux-android-expect.json"),
        ("linux", "desktop", "linux-desktop.html", "linux-desktop-expect.json"),
        ("linux_arm64", "desktop", "linux_arm64-desktop.html", "linux_arm64-desktop-expect.json"),
        ("mac", "android", "mac-android.html", "mac-android-expect.json"),
        ("mac", "desktop", "mac-desktop.html", "mac-desktop-expect.json"),
        ("mac", "ios", "mac-ios.html", "mac-ios-expect.json"),
        ("windows", "android", "mirror-pre-a.html", "mirror-expect.json"),
        ("windows", "android", "mirror-table-before-pre-a.html", "mirror-expect.json"),
        ("windows", "android", "mirror-first-td.html", "mirror-expect.json"),
        ("windows", "android", "mirror-tag-in-a.html", "mirror-expect.json"),
    ],
)
def test_list_versions(monkeypatch, spec_regex, os_name, target, in_file, expect_out_file):
    _html = (DATA_DIR / in_file).read_text("utf-8")
    monkeypatch.setattr(MetadataFactory, "fetch_http", lambda *args, **kwargs: _html)

    expected = json.loads((DATA_DIR / expect_out_file).read_text("utf-8"))
    archive_id = ArchiveId("qt", os_name, target)

    # Every version folder of the listing is read, whatever the version
    parsed = MetadataFactory(archive_id).get_versions_extensions(_html, "qt")
    all_listed = sorted({ver for ver, ext in parsed if ver is not None and ext == ""})
    assert " ".join(str(ver) for ver in all_listed) == " ".join(expected["qt"]["qt"])

    # Test 'aqt list-qt': it shows only the versions this aqt installs
    expected_output = supported_rows(expected["qt"]["qt"])
    all_versions = MetadataFactory(archive_id).getList()
    assert f"{all_versions}" == "\n".join(expected_output)

    # Filter for the latest version only
    latest_ver = MetadataFactory(archive_id, is_latest_version=True).getList()
    assert f"{latest_ver}" == (expected_output[-1].split(" ")[-1] if expected_output else "")

    for row in expected_output:
        spec = SimpleSpec(spec_regex.search(row).group(1))

        # Find the latest version for a particular spec
        latest_ver_for_spec = MetadataFactory(
            archive_id,
            spec=spec,
            is_latest_version=True,
        ).getList()
        assert f"{latest_ver_for_spec}" == row.split(" ")[-1]

        # Find all versions for a particular spec
        all_ver_for_spec = MetadataFactory(
            archive_id,
            spec=spec,
        ).getList()
        assert f"{all_ver_for_spec}" == row


def test_fetch_versions_leaves_out_older_qt(monkeypatch):
    folders = ["qt5_5152", "qt6_673", "qt6_680", "qt6_680_wasm_singlethread", "qt6_6121", "qt6_6130_src_doc_examples"]
    html = "".join(f'<a href="{folder}/">{folder}/</a>\n' for folder in folders)
    monkeypatch.setattr(MetadataFactory, "fetch_http", lambda *args, **kwargs: html)

    archive_id = ArchiveId("qt", "linux", "desktop")
    assert MetadataFactory(archive_id).fetch_versions().flattened() == [Version("6.8.0"), Version("6.12.1")]
    assert MetadataFactory(archive_id, spec=SimpleSpec("6.8")).fetch_versions().flattened() == [Version("6.8.0")]
    assert not MetadataFactory(archive_id, spec=SimpleSpec("<6.8")).fetch_versions()
    assert MetadataFactory(archive_id).fetch_latest_version() == Version("6.12.1")


def test_fetch_versions_passes_over_folders_not_named_after_a_version(monkeypatch):
    folders = ["qt6_7_3", "qt6_7", "qt6_dev", "qt6_x", "qt6_6121"]
    html = "".join(f'<a href="{folder}/">{folder}/</a>\n' for folder in folders)
    monkeypatch.setattr(MetadataFactory, "fetch_http", lambda *args, **kwargs: html)

    assert MetadataFactory(ArchiveId("qt", "all_os", "android")).fetch_versions().flattened() == [Version("6.12.1")]


def windows_680_expected() -> dict:
    return json.loads((DATA_DIR / "windows-680-desktop-expect.json").read_text("utf-8"))


def test_list_qt_modules(monkeypatch):
    archive_id = ArchiveId("qt", "windows", "desktop")
    _xml = (DATA_DIR / "windows-680-desktop-update.xml").read_text("utf-8")
    expect = windows_680_expected()

    monkeypatch.setattr(MetadataFactory, "fetch_http", lambda self, _: _xml)

    assert MetadataFactory(archive_id).fetch_arches(Version("6.8.0")) == expect["architectures"]
    for arch in expect["architectures"]:
        modules = MetadataFactory(archive_id).fetch_modules(Version("6.8.0"), arch)
        assert modules == sorted(expect["modules_by_arch"][arch])


WIN_680_MINGW_QT_ARCHIVES = {
    "MinGW",
    "d3dcompiler_47",
    "opengl32sw",
    "qtbase",
    "qtdeclarative",
    "qtsvg",
    "qttools",
    "qttranslations",
}
WIN_680_MINGW_ADDON_ARCHIVES = {
    "qt3d",
    "qt5compat",
    "qtactiveqt",
    "qtcharts",
    "qtconnectivity",
    "qtdatavis3d",
    "qtgraphs",
    "qtgrpc",
    "qthttpserver",
    "qtimageformats",
    "qtlanguageserver",
    "qtlocation",
    "qtlottie",
    "qtmultimedia",
    "qtnetworkauth",
    "qtpositioning",
    "qtquick3d",
    "qtquick3dphysics",
    "qtquickeffectmaker",
    "qtquicktimeline",
    "qtremoteobjects",
    "qtscxml",
    "qtsensors",
    "qtserialbus",
    "qtserialport",
    "qtshadertools",
    "qtspeech",
    "qtvirtualkeyboard",
    "qtwebchannel",
    "qtwebsockets",
    "qtwebview",
}
WIN_680_DEBUG_INFO_ARCHIVES = {"qtbase", "qtdeclarative", "qtsvg", "qttools"}


@pytest.mark.parametrize(
    "version, arch, modules_to_query, modules_failed_query, expected",
    (
        ("6.8.0", "win64_mingw", [], [], WIN_680_MINGW_QT_ARCHIVES),
        ("6.8.0", "win64_mingw", ["qtcharts"], [], {"qtcharts"}),
        ("6.8.0", "win64_mingw", ["qtcharts", "qtwebview"], [], {"qtcharts", "qtwebview"}),
        ("6.8.0", "win64_mingw", ["all"], [], WIN_680_MINGW_ADDON_ARCHIVES | WIN_680_DEBUG_INFO_ARCHIVES),
        ("6.8.0", "win64_mingw", ["qtwebengine"], ["qtwebengine"], set()),
        ("6.8.0", "win64_mingw", ["qtcharts", "qtnotamodule"], ["qtnotamodule"], set()),
        ("6.8.0", "win64_msvc2022_64", ["debug_info"], [], WIN_680_DEBUG_INFO_ARCHIVES),
    ),
)
def test_list_archives(
    monkeypatch,
    capsys,
    version: str,
    arch: str,
    modules_to_query: List[str],
    modules_failed_query: List[str],
    expected: Set[str],
):
    archive_id = ArchiveId("qt", "windows", "desktop")
    _xml = (DATA_DIR / "windows-680-desktop-update.xml").read_text("utf-8")
    monkeypatch.setattr(MetadataFactory, "fetch_http", lambda self, _: _xml)

    archives_query = [version, arch, *modules_to_query]
    cli_args = ["list-qt", "windows", "desktop", "--archives", *archives_query]
    if not modules_failed_query:
        meta = set(MetadataFactory(archive_id, archives_query=archives_query).getList())
        assert meta == expected

        cli = Cli()
        assert 0 == cli.run(cli_args)
        out, err = capsys.readouterr()
        assert out.rstrip() == " ".join(sorted(expected))
        return

    expected_err_msg = f"The requested modules were not located: {sorted(modules_failed_query)}"
    with pytest.raises(CliInputError) as err:
        MetadataFactory(archive_id, archives_query=archives_query).getList()
    assert err.type == CliInputError
    assert format(err.value).startswith(expected_err_msg)

    cli = Cli()
    assert 1 == cli.run(cli_args)
    out, err = capsys.readouterr()
    assert expected_err_msg in err


def test_list_archives_insufficient_args(capsys):
    cli = Cli()
    assert 1 == cli.run("list-qt mac desktop --archives 5.14.0".split())
    out, err = capsys.readouterr()
    assert err.strip() == "ERROR   : The '--archives' flag requires a 'QT_VERSION' and an 'ARCHITECTURE' parameter."


@pytest.mark.parametrize(
    "xml_content",
    (
        "<Updates><PackageUpdate><badname></badname></PackageUpdate></Updates>",
        "<Updates><PackageUpdate><Name></Name></PackageUpdate></Updates>",
        "<Updates></PackageUpdate><PackageUpdate></Updates><Name></Name>",
    ),
)
def test_list_archives_bad_xml(monkeypatch, xml_content: str):
    archive_id = ArchiveId("qt", "windows", "desktop")
    archives_query = ["6.8.0", "win64_mingw", "qtcharts"]

    monkeypatch.setattr(MetadataFactory, "fetch_http", lambda self, _: xml_content)
    with pytest.raises(ArchiveListError) as e:
        MetadataFactory(archive_id, archives_query=archives_query).getList()
    assert e.type == ArchiveListError


@pytest.mark.parametrize(
    "arch", ["win64_llvm_mingw", "win64_mingw", "win64_msvc2022_64", "win64_msvc2022_arm64_cross_compiled"]
)
def test_long_qt_modules(monkeypatch, arch: str):
    archive_id = ArchiveId("qt", "windows", "desktop")
    _xml = (DATA_DIR / "windows-680-desktop-update.xml").read_text("utf-8")
    expect = windows_680_expected()

    monkeypatch.setattr(MetadataFactory, "fetch_http", lambda self, _: _xml)

    table = MetadataFactory(archive_id, modules_query=ModulesQuery("6.8.0", arch), is_long_listing=True).getList()
    rows = table._rows(table.long_heading_keys)
    # The long listing shows the modules whose name is one word, each with every column filled in
    assert [row[0] for row in rows] == [mod for mod in expect["modules_by_arch"][arch] if "." not in mod]
    assert all(all(cell for cell in row) for row in rows)


@pytest.mark.parametrize(
    "host, target, version, arch, expect_arches",
    [
        ("all_os", "wasm", "6.8.0", "", {"wasm_singlethread", "wasm_multithread"}),
    ],
)
def test_list_wasm_arches(monkeypatch, capsys, host: str, target: str, version: str, arch: str, expect_arches: Set[str]):
    def _mock_fetch_http(_, rest_of_url: str, *args, **kwargs) -> str:
        if rest_of_url.endswith("wasm_singlethread/Updates.xml"):
            return (DATA_DIR / "all_os-680-wasm-single-update.xml").read_text("utf-8")
        elif rest_of_url.endswith("wasm_multithread/Updates.xml"):
            return (DATA_DIR / "all_os-680-wasm-multi-update.xml").read_text("utf-8")
        return ""  # Return empty HTML since we don't need it

    monkeypatch.setattr("aqt.metadata.getUrl", _mock_fetch_http)
    monkeypatch.setattr(MetadataFactory, "fetch_http", _mock_fetch_http)

    cli = Cli()
    cli._setup_settings()
    assert 0 == cli.run(["list-qt", host, target, "--arch", version])
    out, err = capsys.readouterr()
    assert set(out.strip().split()) == expect_arches


@pytest.mark.parametrize(
    "args, expect",
    (
        ("--modules latest win64_mingw", ["modules_by_arch", "win64_mingw"]),
        ("--spec 6.8 --modules latest win64_msvc2022_64", ["modules_by_arch", "win64_msvc2022_64"]),
        ("--modules 6.8.0 win64_llvm_mingw", ["modules_by_arch", "win64_llvm_mingw"]),
        ("--modules 6.8.0 win64_mingw", ["modules_by_arch", "win64_mingw"]),
        ("--modules 6.8.0 win64_msvc2022_64", ["modules_by_arch", "win64_msvc2022_64"]),
        (
            "--modules 6.8.0 win64_msvc2022_arm64_cross_compiled",
            ["modules_by_arch", "win64_msvc2022_arm64_cross_compiled"],
        ),
        ("--spec 6.8 --arch latest", ["architectures"]),
        ("--arch latest", ["architectures"]),
        ("--arch 6.8.0", ["architectures"]),
    ),
)
def test_list_qt_cli(
    monkeypatch,
    capsys,
    args: str,
    expect: List[str],
):
    version_string_to_replace = "qt6.680"
    # 'expect' is a list of keys to follow to the expected values.
    expected_dict = windows_680_expected()
    for key in expect:  # Follow the chain of keys to the list of values.
        expected_dict = expected_dict[key]
    assert isinstance(expected_dict, list)
    expect_set = set(expected_dict)

    def _mock_fetch_http(_, rest_of_url, *args, **kwargs: str) -> str:
        if "/extensions/" in rest_of_url:
            raise ArchiveDownloadError(f"No extension at {rest_of_url}")
        htmltext = (DATA_DIR / "windows-desktop-6121.html").read_text("utf-8")
        if not rest_of_url.endswith("Updates.xml"):
            return htmltext

        xmltext = (DATA_DIR / "windows-680-desktop-update.xml").read_text("utf-8")
        # If we are serving an Updates.xml, `aqt list` will look for a Qt version number.
        # We will replace the version numbers in the file with the requested version.
        match = re.search(r"qt(\d)_(\d+)", rest_of_url)
        assert match
        major, version_nodot = match.groups()
        desired_version_string = f"qt{major}.{version_nodot}"
        return xmltext.replace(version_string_to_replace, desired_version_string)

    monkeypatch.setattr(MetadataFactory, "fetch_http", _mock_fetch_http)

    cli = Cli()
    assert 0 == cli.run(["list-qt", "windows", "desktop", *args.split()])
    out, err = capsys.readouterr()
    output_set = set(out.strip().split())
    assert output_set == expect_set


def mock_android_updates(monkeypatch, missing_extensions: Set[str] = set()):
    """Serves an Updates.xml for each Android extension folder of a Qt version, except the missing ones."""

    def _mock_fetch_http(_, rest_of_url, *args, **kwargs: str) -> str:
        assert rest_of_url.endswith("Updates.xml"), f"Fetched unexpected file at {rest_of_url}"
        match = re.search(r"/all_os/android/qt6_(?P<ver>\d+)/qt6_(?P=ver)_(?P<arch>\w+)/Updates\.xml$", rest_of_url)
        assert match, f"Fetched unexpected file at {rest_of_url}"
        if match.group("arch") in missing_extensions:
            raise ArchiveDownloadError(f"No such file at {rest_of_url}")

        xmltext = (DATA_DIR / "windows-620-android-armv7-update.xml").read_text("utf-8")
        # Put the requested version and architecture into the file.
        return xmltext.replace("qt6.620", f"qt6.{match.group('ver')}").replace("armv7", match.group("arch"))

    monkeypatch.setattr(MetadataFactory, "fetch_http", _mock_fetch_http)


@pytest.mark.parametrize("qt_ver_str", ("6.8.0", "6.12.0"))
def test_list_android_arches(monkeypatch, capsys, qt_ver_str: str):
    expect = ["android_arm64_v8a", "android_armv7", "android_x86", "android_x86_64"]
    mock_android_updates(monkeypatch)

    # Unit test:
    archive_id = ArchiveId("qt", "all_os", "android")
    actual_arches = MetadataFactory(archive_id).fetch_arches(Version(qt_ver_str))
    assert actual_arches == expect

    # Integration test:
    cli = Cli()
    assert 0 == cli.run(["list-qt", "all_os", "android", "--arch", qt_ver_str])
    out, err = capsys.readouterr()
    assert out.strip().split() == expect


def test_list_missing_extension_updates(monkeypatch, capsys):
    """Require that MetadataFactory is resilient to a missing Updates.xml of one extension"""
    mock_android_updates(monkeypatch, missing_extensions={"x86"})

    cli = Cli()
    rv = cli.run("list-qt all_os android --arch 6.8.0".split())
    assert rv == 0
    out, err = capsys.readouterr()
    assert out.strip().split() == ["android_arm64_v8a", "android_armv7", "android_x86_64"]


@pytest.mark.parametrize(
    "cmd, host, expect",
    (
        ("list-qt", "windows", {"desktop", "android"}),
        ("list-qt", "windows_arm64", {"desktop"}),
        ("list-qt", "linux", {"desktop", "android"}),
        ("list-qt", "linux_arm64", {"desktop"}),
        ("list-qt", "mac", {"desktop", "android", "ios"}),
        ("list-qt", "all_os", {"wasm", "android"}),
    ),
)
def test_list_targets(capsys, cmd: str, host: str, expect: Set[str]):
    cli = Cli()
    cli.run([cmd, host])
    out, err = capsys.readouterr()
    output_set = set(out.strip().split())
    assert output_set == expect


@pytest.mark.parametrize(
    "cmd, host, target",
    (
        ("list-qt", "windows", "ios"),
        ("list-qt", "linux", "ios"),
    ),
)
def test_list_wrong_target(capsys, cmd: str, host: str, target: str):
    expect = f"ERROR   : '{target}' is not a valid target for host '{host}'"

    cli = Cli()
    return_code = cli.run([cmd, host, target])
    out, err = capsys.readouterr()
    assert return_code == 1
    assert err.strip() == expect


@pytest.mark.parametrize(
    "cmd, spec",
    (
        ("list-qt", "not a spec"),
        ("list-qt", "1...3"),
        ("list-qt", ""),
        ("list-qt", ">3 <5"),
    ),
)
def test_invalid_spec(capsys, cmd: str, spec: str):
    expect_prefix = f"ERROR   : Invalid version specification: '{spec}'"
    host, target = "linux", "desktop"
    cli = Cli()
    return_code = cli.run([cmd, host, target, "--spec", spec])
    out, err = capsys.readouterr()
    assert return_code == 1
    assert err.strip().startswith(expect_prefix)


mac_qt = ArchiveId("qt", "mac", "desktop")
doc_qt = ArchiveId("qt", "all_os", ArchiveId.DOC_TARGET)
wrong_qt_version_msg = "Please use 'aqt list-qt mac desktop' to show versions of Qt available."
wrong_arch_msg = "Please use 'aqt list-qt mac desktop --arch <QT_VERSION>' to list valid architectures."


@pytest.mark.parametrize(
    "meta, expected_message",
    (
        (MetadataFactory(mac_qt), []),
        (
            MetadataFactory(mac_qt, spec=SimpleSpec("5.0")),
            ["Please use 'aqt list-qt mac desktop' to check that versions of qt exist within the spec '5.0'."],
        ),
        (
            MetadataFactory(mac_qt, architectures_ver="1.2.3"),
            [wrong_qt_version_msg],
        ),
        (
            MetadataFactory(mac_qt, modules_query=ModulesQuery("1.2.3", "clang_64")),
            [wrong_qt_version_msg, wrong_arch_msg],
        ),
        (
            MetadataFactory(mac_qt, archives_query=["1.2.3", "clang_64", "a module", "another module"]),
            [
                "Please use 'aqt list-qt mac desktop' to show versions of Qt available.",
                "Please use 'aqt list-qt mac desktop --arch <QT_VERSION>' to show architectures available.",
                "Please use 'aqt list-qt mac desktop --modules <QT_VERSION>' to show modules available.",
            ],
        ),
        (
            MetadataFactory(mac_qt, archives_query=["1.2.3", "clang_64"]),
            [
                "Please use 'aqt list-qt mac desktop' to show versions of Qt available.",
                "Please use 'aqt list-qt mac desktop --arch <QT_VERSION>' to show architectures available.",
            ],
        ),
        (
            MetadataFactory(mac_qt, spec=SimpleSpec("<5.9")),
            ["Please use 'aqt list-qt mac desktop' to check that versions of qt exist within the spec '<5.9'."],
        ),
        (
            MetadataFactory(doc_qt, doc_query=DocQuery(Version("6.8.1"), False)),
            ["Please use 'aqt list-qt <host> desktop' to show versions of Qt available."],
        ),
    ),
)
def test_suggested_follow_up(meta: MetadataFactory, expected_message: str):
    assert suggested_follow_up(meta) == expected_message


def test_format_suggested_follow_up():
    suggestions = [
        "Please use 'aqt list-qt mac desktop --arch <QT_VERSION>' to show architectures available.",
        "Please use 'aqt list-qt mac desktop' to show versions of Qt available.",
    ]
    expected = (
        "==============================Suggested follow-up:==============================\n"
        "* Please use 'aqt list-qt mac desktop --arch <QT_VERSION>' to show architectures available.\n"
        "* Please use 'aqt list-qt mac desktop' to show versions of Qt available."
    )
    ex = AqtException("msg", suggested_action=suggestions)
    assert ex._format_suggested_follow_up() == expected


def test_format_suggested_follow_up_empty():
    ex = AqtException("msg", suggested_action=[])
    assert format(ex) == "msg"


@pytest.mark.parametrize(
    "meta, expect",
    (
        (
            MetadataFactory(ArchiveId("qt", "mac", "desktop"), spec=SimpleSpec("5.42")),
            "qt/mac/desktop with spec 5.42",
        ),
        (
            MetadataFactory(ArchiveId("qt", "mac", "desktop"), spec=SimpleSpec("5.42")),
            "qt/mac/desktop with spec 5.42",
        ),
        (MetadataFactory(ArchiveId("qt", "mac", "desktop")), "qt/mac/desktop"),
        (
            MetadataFactory(ArchiveId("qt", "mac", "desktop")),
            "qt/mac/desktop",
        ),
    ),
)
def test_list_describe_filters(meta: MetadataFactory, expect: str):
    assert meta.describe_filters() == expect


@pytest.mark.parametrize(
    "archive_id, spec, version_str, arch, expect",
    (
        (mac_qt, None, "6.12.42", None, Version("6.12.42")),
        (mac_qt, None, "6.8.0", None, Version("6.8.0")),
        (
            mac_qt,
            None,
            "6.7.3",
            None,
            CliInputError("This aqt installs Qt 6.8.0 and newer; Qt 6.7.3 is older than that."),
        ),
        (
            mac_qt,
            None,
            "5.12.42",
            None,
            CliInputError("This aqt installs Qt 6.8.0 and newer; Qt 5.12.42 is older than that."),
        ),
        (
            mac_qt,
            None,
            "not a version",
            None,
            CliInputError("Invalid version string: 'not a version'"),
        ),
        (mac_qt, None, "latest", None, Version("6.12.1")),
        (mac_qt, SimpleSpec("6.8"), "latest", None, Version("6.8.3")),
        (mac_qt, SimpleSpec("<6.11"), "latest", "clang_64", Version("6.10.2")),
        (
            mac_qt,
            SimpleSpec("5"),
            "latest",
            None,
            CliInputError("There is no latest version of Qt with the criteria 'qt/mac/desktop with spec 5'"),
        ),
        (
            mac_qt,
            SimpleSpec("6.7"),
            "latest",
            None,
            CliInputError("There is no latest version of Qt with the criteria 'qt/mac/desktop with spec 6.7'"),
        ),
    ),
)
def test_list_to_version(monkeypatch, archive_id, spec, version_str, arch: Optional[str], expect):
    _html = (DATA_DIR / "windows-desktop-6121.html").read_text("utf-8")
    monkeypatch.setattr(MetadataFactory, "fetch_http", lambda *args, **kwargs: _html)

    if isinstance(expect, Exception):
        with pytest.raises(CliInputError) as error:
            MetadataFactory(archive_id, spec=spec)._to_version(version_str, arch)
        assert error.type == CliInputError
        assert str(expect) == str(error.value)
    else:
        assert MetadataFactory(archive_id, spec=spec)._to_version(version_str, arch) == expect


def test_list_old_qt_cli(monkeypatch, capsys):
    def _mock(*args, **kwargs):
        assert False, "Fetched metadata for a Qt that aqt does not install"

    monkeypatch.setattr(MetadataFactory, "fetch_http", _mock)

    cli = Cli()
    assert 1 == cli.run("list-qt windows desktop --modules 6.7.3 win64_mingw".split())
    out, err = capsys.readouterr()
    assert "This aqt installs Qt 6.8.0 and newer; Qt 6.7.3 is older than that." in err


LONG_MODULES_WIN_680_110 = (
    "   Module Name                     Display Name                  Release Date   Download Size   Installed Size\n"
    "==============================================================================================================\n"
    "debug_info           Desktop MinGW 13.1.0 64-bit debug           2024-10-03     883.9M          5.6G          \n"
    "                     information files                                                                        \n"
    "qt3d                 Qt 3D for MinGW 13.1.0 64-bit               2024-10-03     3.2M            24.2M         \n"
    "qt5compat            Qt 5 Compatibility Module for MinGW         2024-10-03     706.7K          2.6M          \n"
    "                     13.1.0 64-bit                                                                            \n"
    "qtactiveqt           Active Qt for MinGW 13.1.0 64-bit           2024-10-03     6.2M            34.1M         \n"
    "qtcharts             Qt Charts for MinGW 13.1.0 64-bit           2024-10-03     774.2K          8.2M          \n"
    "qtconnectivity       Qt Connectivity for MinGW 13.1.0 64-bit     2024-10-03     219.3K          1.5M          \n"
    "qtdatavis3d          Qt Data Visualization for MinGW 13.1.0      2024-10-03     598.7K          4.7M          \n"
    "                     64-bit                                                                                   \n"
    "qtgraphs             Qt Graphs for MinGW 13.1.0 64-bit           2024-10-03     757.3K          6.2M          \n"
    "qtgrpc               Qt Protobuf and Qt GRPC for MinGW 13.1.0    2024-10-03     4.0M            34.4M         \n"
    "                     64-bit                                                                                   \n"
    "qthttpserver         Qt HTTP Server for MinGW 13.1.0 64-bit      2024-10-03     91.3K           470.2K        \n"
    "qtimageformats       Qt Image Formats for MinGW 13.1.0 64-bit    2024-10-03     398.3K          1.3M          \n"
    "qtlanguageserver     Qt language Server for MinGW 13.1.0         2024-10-03     7.6M            55.6M         \n"
    "                     64-bit                                                                                   \n"
    "qtlocation           Qt Location for MinGW 13.1.0 64-bit         2024-10-03     663.2K          5.4M          \n"
    "qtlottie             Qt Lottie Animation for MinGW 13.1.0        2024-10-03     144.0K          820.2K        \n"
    "                     64-bit                                                                                   \n"
    "qtmultimedia         Qt Multimedia for MinGW 13.1.0 64-bit       2024-10-03     16.8M           101.1M        \n"
    "qtnetworkauth        Qt Network Authorization for MinGW 13.1.0   2024-10-03     99.6K           618.4K        \n"
    "                     64-bit                                                                                   \n"
    "qtpositioning        Qt Positioning for MinGW 13.1.0 64-bit      2024-10-03     385.9K          2.6M          \n"
    "qtquick3d            Qt Quick 3D for MinGW 13.1.0 64-bit         2024-10-03     17.4M           100.3M        \n"
    "qtquick3dphysics     Qt Quick 3D Physics for MinGW 13.1.0        2024-10-03     35.0M           198.0M        \n"
    "                     64-bit                                                                                   \n"
    "qtquickeffectmaker   Qt Quick Effect Maker for MinGW 13.1.0      2024-10-03     3.8M            4.9M          \n"
    "                     64-bit                                                                                   \n"
    "qtquicktimeline      Qt Quick Timeline for MinGW 13.1.0 64-bit   2024-10-03     85.5K           615.2K        \n"
    "qtremoteobjects      Qt Remote Objects for MinGW 13.1.0 64-bit   2024-10-03     449.7K          2.1M          \n"
    "qtscxml              Qt State Machine for MinGW 13.1.0 64-bit    2024-10-03     485.0K          3.2M          \n"
    "qtsensors            Qt Sensors for MinGW 13.1.0 64-bit          2024-10-03     181.8K          2.1M          \n"
    "qtserialbus          Qt SerialBus for MinGW 13.1.0 64-bit        2024-10-03     279.9K          1.6M          \n"
    "qtserialport         Qt SerialPort for MinGW 13.1.0 64-bit       2024-10-03     65.1K           299.3K        \n"
    "qtshadertools        Qt Shader Tools for MinGW 13.1.0 64-bit     2024-10-03     1.5M            5.2M          \n"
    "qtspeech             Qt Speech for MinGW 13.1.0 64-bit           2024-10-03     115.5K          620.8K        \n"
    "qtvirtualkeyboard    Qt Virtual Keyboard for MinGW 13.1.0        2024-10-03     2.2M            6.6M          \n"
    "                     64-bit                                                                                   \n"
    "qtwebchannel         Qt WebChannel for MinGW 13.1.0 64-bit       2024-10-03     132.1K          641.7K        \n"
    "qtwebsockets         Qt WebSockets for MinGW 13.1.0 64-bit       2024-10-03     107.1K          591.9K        \n"
    "qtwebview            Qt WebView for MinGW 13.1.0 64-bit          2024-10-03     76.3K           629.6K        \n"
)
LONG_MODULES_WIN_680_80 = (
    "   Module Name                          Display Name                    \n"
    "========================================================================\n"
    "debug_info           Desktop MinGW 13.1.0 64-bit debug information files\n"
    "qt3d                 Qt 3D for MinGW 13.1.0 64-bit                      \n"
    "qt5compat            Qt 5 Compatibility Module for MinGW 13.1.0 64-bit  \n"
    "qtactiveqt           Active Qt for MinGW 13.1.0 64-bit                  \n"
    "qtcharts             Qt Charts for MinGW 13.1.0 64-bit                  \n"
    "qtconnectivity       Qt Connectivity for MinGW 13.1.0 64-bit            \n"
    "qtdatavis3d          Qt Data Visualization for MinGW 13.1.0 64-bit      \n"
    "qtgraphs             Qt Graphs for MinGW 13.1.0 64-bit                  \n"
    "qtgrpc               Qt Protobuf and Qt GRPC for MinGW 13.1.0 64-bit    \n"
    "qthttpserver         Qt HTTP Server for MinGW 13.1.0 64-bit             \n"
    "qtimageformats       Qt Image Formats for MinGW 13.1.0 64-bit           \n"
    "qtlanguageserver     Qt language Server for MinGW 13.1.0 64-bit         \n"
    "qtlocation           Qt Location for MinGW 13.1.0 64-bit                \n"
    "qtlottie             Qt Lottie Animation for MinGW 13.1.0 64-bit        \n"
    "qtmultimedia         Qt Multimedia for MinGW 13.1.0 64-bit              \n"
    "qtnetworkauth        Qt Network Authorization for MinGW 13.1.0 64-bit   \n"
    "qtpositioning        Qt Positioning for MinGW 13.1.0 64-bit             \n"
    "qtquick3d            Qt Quick 3D for MinGW 13.1.0 64-bit                \n"
    "qtquick3dphysics     Qt Quick 3D Physics for MinGW 13.1.0 64-bit        \n"
    "qtquickeffectmaker   Qt Quick Effect Maker for MinGW 13.1.0 64-bit      \n"
    "qtquicktimeline      Qt Quick Timeline for MinGW 13.1.0 64-bit          \n"
    "qtremoteobjects      Qt Remote Objects for MinGW 13.1.0 64-bit          \n"
    "qtscxml              Qt State Machine for MinGW 13.1.0 64-bit           \n"
    "qtsensors            Qt Sensors for MinGW 13.1.0 64-bit                 \n"
    "qtserialbus          Qt SerialBus for MinGW 13.1.0 64-bit               \n"
    "qtserialport         Qt SerialPort for MinGW 13.1.0 64-bit              \n"
    "qtshadertools        Qt Shader Tools for MinGW 13.1.0 64-bit            \n"
    "qtspeech             Qt Speech for MinGW 13.1.0 64-bit                  \n"
    "qtvirtualkeyboard    Qt Virtual Keyboard for MinGW 13.1.0 64-bit        \n"
    "qtwebchannel         Qt WebChannel for MinGW 13.1.0 64-bit              \n"
    "qtwebsockets         Qt WebSockets for MinGW 13.1.0 64-bit              \n"
    "qtwebview            Qt WebView for MinGW 13.1.0 64-bit                 \n"
)


@pytest.mark.parametrize(
    "columns, use_cli, expect",
    (
        (110, False, LONG_MODULES_WIN_680_110),
        (80, False, LONG_MODULES_WIN_680_80),
        (110, True, LONG_MODULES_WIN_680_110),
        (80, True, LONG_MODULES_WIN_680_80),
    ),
)
def test_show_list_long_qt_modules(capsys, monkeypatch, columns: int, use_cli: bool, expect: str):
    update_xml = (DATA_DIR / "windows-680-desktop-update.xml").read_text("utf-8")
    monkeypatch.setattr(MetadataFactory, "fetch_http", lambda self, _: update_xml)

    cli = Cli()

    # Patching get_terminal_size prevents successful instantiation of Cli, so do it afterwards:
    monkeypatch.setattr(shutil, "get_terminal_size", lambda fallback: os.terminal_size((columns, 24)))

    if use_cli:
        return_code = cli.run("list-qt windows desktop --long-modules 6.8.0 win64_mingw".split())
        assert return_code == 0
    else:
        meta = MetadataFactory(
            ArchiveId("qt", "windows", "desktop"),
            modules_query=ModulesQuery("6.8.0", "win64_mingw"),
            is_long_listing=True,
        )
        show_list(meta)
    out, err = capsys.readouterr()
    sys.stdout.write(out)
    sys.stderr.write(err)
    assert out == expect


def test_show_list_versions(monkeypatch, capsys):
    _html = (DATA_DIR / "windows-desktop-6121.html").read_text("utf-8")
    monkeypatch.setattr(MetadataFactory, "fetch_http", lambda *args: _html)

    expect_file = DATA_DIR / "windows-desktop-6121-expect.json"
    expected = "\n".join(supported_rows(json.loads(expect_file.read_text("utf-8"))["qt"]["qt"])) + "\n"

    show_list(MetadataFactory(mac_qt))
    out, err = capsys.readouterr()
    assert out == expected


def test_show_list_empty(monkeypatch, capsys):
    monkeypatch.setattr(MetadataFactory, "getList", lambda self: [])
    meta = MetadataFactory(mac_qt)
    with pytest.raises(EmptyMetadata) as error:
        show_list(meta)
    assert error.type == EmptyMetadata
    assert format(error.value) == "No versions available for this request."


@pytest.mark.parametrize(
    "exception_class, error_msg, source",
    (
        (ArchiveConnectionError, "Failure to connect to some url", "aqt.metadata.getUrl"),
        (ArchiveDownloadError, "Failure to download some xml file", "aqt.metadata.getUrl"),
    ),
)
def test_show_list_bad_connection(monkeypatch, capsys, exception_class, error_msg, source):
    def mock(*args, **kwargs):
        raise exception_class(error_msg)

    monkeypatch.setattr(source, mock)
    meta = MetadataFactory(mac_qt, spec=SimpleSpec("<5.9"))
    with pytest.raises(exception_class) as error:
        show_list(meta)
    assert error.type == exception_class
    assert format(error.value) == (
        f"{error_msg}\n"
        "==============================Suggested follow-up:==============================\n"
        "* Please use 'aqt list-qt mac desktop' to check that versions of qt exist within the spec '<5.9'."
    )


@pytest.mark.parametrize(
    "exception_class, error_msg, source", ((ArchiveConnectionError, "Failure to connect", "aqt.helper.getUrl"),)
)
def test_show_list_bad_connection_for_checksum(monkeypatch, capsys, exception_class, error_msg, source):
    def mock(*args, **kwargs):
        raise exception_class(error_msg)

    monkeypatch.setattr(source, mock)

    cli = Cli()
    cli.run("list-qt linux desktop --arch 6.8.0".split())
    out, err = capsys.readouterr()
    sys.stdout.write(out)
    sys.stderr.write(err)

    assert (
        err == "ERROR   : Failed to download checksum for the file 'Updates.xml' from mirrors "
        "'['https://download.qt.io']\n"
        "==============================Suggested follow-up:==============================\n"
        "* Check your internet connection\n"
        "* If this Qt version was released very recently, try again later: "
        "its checksums may not be on Qt's server yet\n"
        "* Consider modifying `requests.max_retries_to_retrieve_hash` in settings.ini\n"
        "* Consider modifying `mirrors.trusted_mirrors` in settings.ini\n"
        "* Please use 'aqt list-qt linux desktop' to show versions of Qt available.\n"
    )


def test_fetch_http_ok(monkeypatch):
    html_content = b"some_html_content"
    base_url = "https://alt.baseurl.com"

    def mock_getUrl(url: str, *args, **kwargs) -> str:
        assert url.startswith(base_url)
        return str(html_content)

    monkeypatch.setattr("aqt.metadata.get_hash", lambda *args, **kwargs: hashlib.sha256(html_content).hexdigest())
    monkeypatch.setattr("aqt.metadata.getUrl", mock_getUrl)
    assert MetadataFactory(mac_qt, base_url=base_url).fetch_http("some_url") == str(html_content)


def test_fetch_http_failover(monkeypatch):
    urls_requested = set()

    def _mock(url, **kwargs):
        urls_requested.add(url)
        if len(urls_requested) <= 1:
            raise ArchiveDownloadError()
        return "some_html_content"

    monkeypatch.setattr("aqt.metadata.get_hash", lambda *args, **kwargs: hashlib.sha256(b"some_html_content").hexdigest())
    monkeypatch.setattr("aqt.metadata.getUrl", _mock)

    # Require that the first attempt failed, but the second did not
    assert MetadataFactory(mac_qt).fetch_http("some_url") == "some_html_content"
    assert len(urls_requested) == 2


@pytest.mark.parametrize("exception_on_error", (ArchiveDownloadError, ArchiveConnectionError))
def test_fetch_http_download_error(monkeypatch, exception_on_error):
    urls_requested = set()

    def _mock(url, **kwargs):
        urls_requested.add(url)
        raise exception_on_error()

    monkeypatch.setattr("aqt.metadata.get_hash", lambda *args, **kwargs: hashlib.sha256(b"some_html_content").hexdigest())
    monkeypatch.setattr("aqt.metadata.getUrl", _mock)
    with pytest.raises(exception_on_error) as e:
        MetadataFactory(mac_qt).fetch_http("some_url")
    assert e.type == exception_on_error

    # Require that a fallback url was tried
    assert len(urls_requested) == 2


@pytest.mark.parametrize(
    "host, is_msvc, expected, all_arches",
    (
        ("windows", False, "win64_mingw", ["win64_llvm_mingw", "win64_mingw", "win64_msvc2022_64"]),
        ("windows", False, "win64_mingw81", ["win64_msvc2013_64", "win64_mingw81", "win64_mingw"]),
        ("windows", False, "win64_mingw73", ["win64_msvc2013_64", "win64_mingw53", "win64_mingw73"]),
        ("windows", False, "win64_mingw", ["win64_msvc2013_64", "win64_mingw", "win64_mingw"]),
        ("windows", False, EmptyMetadata(), []),
        ("windows", False, EmptyMetadata(), ["win64_llvm_mingw", "win64_msvc2022_64"]),
        ("windows", True, "win64_msvc2022_64", ["should not fetch arches"]),
        ("linux", False, "linux_gcc_64", ["should not fetch arches"]),
        ("linux_arm64", False, "linux_gcc_arm64", ["should not fetch arches"]),
        ("mac", False, "clang_64", ["should not fetch arches"]),
    ),
)
def test_select_default_mingw(monkeypatch, host: str, is_msvc: bool, expected: Union[str, Exception], all_arches: List[str]):
    monkeypatch.setattr("aqt.metadata.MetadataFactory.fetch_arches", lambda *args, **kwargs: all_arches)
    meta = MetadataFactory(ArchiveId("qt", host, "desktop"))

    if isinstance(expected, Exception):
        with pytest.raises(type(expected)) as e:
            meta.fetch_default_desktop_arch(Version("6.8.0"), is_msvc)
        assert e.type is type(expected)
    else:
        actual_arch = meta.fetch_default_desktop_arch(Version("6.8.0"), is_msvc)
        assert actual_arch == expected


@pytest.mark.parametrize(
    "expected_result, installed_files",
    (
        ("mingw_64", ["mingw_64/bin/qmake.exe", "msvc2022_64/bin/qmake.exe"]),
        (None, ["msvc2022_64/bin/qmake.exe"]),
        (None, ["mingw_win/bin/qmake.exe"]),  # Bad directory: mingw_win does not fit the mingw naming convention
        (None, ["mingw_64/bin/qmake", "msvc2022_64/bin/qmake.exe"]),
        ("mingw_64", ["llvm-mingw_64/bin/qmake.exe", "mingw_64/bin/qmake.exe"]),
        ("mingw81_64", ["mingw73_64/bin/qmake.exe", "mingw81_64/bin/qmake.exe"]),
        ("mingw73_64", ["mingw73_64/bin/qmake.exe", "mingw_64/bin/qmake.exe"]),
    ),
)
def test_find_installed_qt_mingw_dir(expected_result: str, installed_files: List[str]):
    qt_ver = "6.8.0"
    host = "windows"

    # Setup a mock install directory that includes some installed files
    with TemporaryDirectory() as base_dir:
        base_path = Path(base_dir)
        for file in installed_files:
            path = base_path / qt_ver / file
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("Mock installed file")

        actual_result = QtRepoProperty.find_installed_desktop_qt_dir(host, base_path, Version(qt_ver))
        assert (actual_result.name if actual_result else None) == expected_result


@pytest.mark.parametrize(
    "host, is_msvc, installed_dir",
    (
        ("mac", False, "macos"),
        ("linux", False, "gcc_64"),
        ("linux", False, "gcc_arm64"),
        ("windows", True, "msvc2022_64"),
    ),
)
def test_find_installed_desktop_qt_dir(host: str, is_msvc: bool, installed_dir: str):
    version = Version("6.12.0")
    qmake = "bin/qmake.exe" if host == "windows" else "bin/qmake"
    with TemporaryDirectory() as base_dir:
        base_path = Path(base_dir)
        assert QtRepoProperty.find_installed_desktop_qt_dir(host, base_path, version, is_msvc) is None
        path = base_path / "6.12.0" / installed_dir / qmake
        path.parent.mkdir(parents=True)
        path.write_text("Mock installed file")
        assert QtRepoProperty.find_installed_desktop_qt_dir(host, base_path, version, is_msvc) == path.parent.parent


@pytest.mark.parametrize("long_listing", [False, True])
@pytest.mark.parametrize("qt_version", ["6.8.3", "6.12.0", "6.14.0"])
@pytest.mark.parametrize("versioned_since", ["6.12.0", "6.14.0"])
@pytest.mark.parametrize("missing", ["none", "unversioned", "index", "versioned"])
def test_list_versioned_extensions(monkeypatch, long_listing, qt_version, missing, versioned_since):
    factory = MetadataFactory(ArchiveId("qt", "windows", "desktop"))
    arch = "win64_msvc2022_64"
    qt_digits = qt_version.replace(".", "")
    root = f"online/qtsdkrepository/windows_x86/extensions/qtwebengine/{qt_digits}"
    threshold = Version(versioned_since)
    is_versioned = Version(qt_version) >= threshold
    # qtdummyext stands for an extension that no listed Qt versions apart from Qt yet
    monkeypatch.setattr(aqt.metadata, "KNOWN_EXTENSIONS", {"qtwebengine": threshold, "qtdummyext": Version("99.0.0")})
    monkeypatch.setattr(factory, "_fetch_module_metadata", lambda *args: {})
    requested = []

    def fetch_http(url, checksum):
        assert checksum is False
        assert is_versioned
        assert url == root + "/"
        if missing == "index":
            raise ArchiveDownloadError("No directory listing")
        assert url == root + "/"
        folders = ["61400", "61500", "610", "61400", "61", "71400", "61400_backup", "6ab0", "main"]
        return "".join(f'<a href="{folder}/">{folder}/</a>' for folder in folders)

    def fetch_metadata(url):
        requested.append(url)
        if "qtdummyext" in url:
            assert url.endswith(f"/{qt_digits}/msvc2022_64/")
            return {f"extensions.qtdummyext.{qt_digits}.{arch}": {}}
        suffix = url[len(root) :].strip("/")
        assert suffix in ["msvc2022_64", "61400/msvc2022_64", "61500/msvc2022_64", "610/msvc2022_64"]
        versioned = "/" in suffix
        assert versioned == is_versioned
        if (missing == "unversioned" and not versioned) or (missing == "versioned" and versioned):
            raise ArchiveDownloadError("No architecture metadata")
        segment = suffix.split("/")[0] + "." if versioned else ""
        prefix = f"extensions.qtwebengine.{qt_digits}.{segment}"
        return {
            prefix + arch: {"DisplayName": "Qt WebEngine"},
            prefix + "debug_information." + arch: {},
            prefix + "win64_msvc2022_arm64_cross_compiled": {},
        }

    monkeypatch.setattr(factory, "fetch_http", fetch_http)
    monkeypatch.setattr(factory, "_fetch_extension_metadata", fetch_metadata)
    expected = {"qtdummyext"}
    if not is_versioned and missing != "unversioned":
        expected.add("qtwebengine")
    if is_versioned and missing not in ("index", "versioned"):
        expected.update(["qtwebengine@6.1.0", "qtwebengine@6.140.0", "qtwebengine@6.150.0"])
    if long_listing:
        result = factory.fetch_long_modules(Version(qt_version), arch).table_data
        assert set(result) == expected
        for name in expected - {"qtdummyext"}:
            assert result[name] == {"DisplayName": "Qt WebEngine"}
    else:
        assert factory.fetch_modules(Version(qt_version), arch) == sorted(expected)
    assert len(requested) == len(set(requested))


def test_known_extensions_versioning():
    assert KNOWN_EXTENSIONS == {"qtpdf": Version("6.12.0"), "qtwebengine": Version("6.12.0")}


def doc_681_expected_archives() -> Set[str]:
    _json = json.loads((DATA_DIR / "all_os-681-src-doc-example-expect.json").read_text("utf-8"))
    return set(_json["doc"]["archives"])


# The add-on modules of Qt 6.8.1 whose documentation has archives to download
DOC_681_MODULES = [
    "qt3d",
    "qt5compat",
    "qtactiveqt",
    "qtbluetooth",
    "qtcharts",
    "qtdatavis3d",
    "qtgraphs",
    "qtgrpc",
    "qthttpserver",
    "qtimageformats",
    "qtlocation",
    "qtlottie",
    "qtmultimedia",
    "qtnetworkauth",
    "qtnfc",
    "qtpositioning",
    "qtquick3d",
    "qtquick3dphysics",
    "qtquickeffectmaker",
    "qtquicktimeline",
    "qtremoteobjects",
    "qtscxml",
    "qtsensors",
    "qtserialbus",
    "qtserialport",
    "qtshadertools",
    "qtspeech",
    "qtvirtualkeyboard",
    "qtwaylandcompositor",
    "qtwebchannel",
    "qtwebsockets",
    "qtwebview",
]


def test_doc_target():
    assert ArchiveId.DOC_TARGET not in ArchiveId.TARGETS_FOR_HOST["all_os"]
    assert ArchiveId("qt", "all_os", ArchiveId.DOC_TARGET).target == "qt"
    for host in ("windows", "linux", "mac"):
        with pytest.raises(ValueError) as e:
            ArchiveId("qt", host, ArchiveId.DOC_TARGET)
        assert format(e.value) == "Target 'qt' is invalid"

    # The documentation is listed with list-doc, never with list-qt
    with pytest.raises(SystemExit):
        Cli().run(["list-qt", "all_os", ArchiveId.DOC_TARGET])


@pytest.mark.parametrize(
    "linesep, folder",
    (("\n", "unix_line_endings_src"), ("\r\n", "windows_line_endings_src")),
)
def test_doc_extension(monkeypatch, linesep: str, folder: str):
    monkeypatch.setattr(os, "linesep", linesep)
    assert QtRepoProperty.doc_extension() == folder


def mock_doc_updates(monkeypatch, linesep: str = "\n"):
    folder = "windows_line_endings_src" if linesep == "\r\n" else "unix_line_endings_src"
    url = re.compile(rf"^online/qtsdkrepository/all_os/qt/qt6_681_{folder}/Updates\.xml$")

    def mock_fetch(self, rest_of_url, *args, **kwargs):
        assert url.search(rest_of_url), f"Unexpected URL: {rest_of_url}"
        return (DATA_DIR / "all_os-681-src-doc-example-update.xml").read_text("utf-8")

    monkeypatch.setattr(os, "linesep", linesep)
    monkeypatch.setattr(MetadataFactory, "fetch_http", mock_fetch)


@pytest.mark.parametrize("linesep", ("\n", "\r\n"))
def test_list_doc_archives(monkeypatch, linesep: str):
    mock_doc_updates(monkeypatch, linesep)
    meta = MetadataFactory(doc_qt, doc_query=DocQuery(Version("6.8.1"), False))
    assert meta.request_type == "archives for doc"
    assert set(meta.getList()) == doc_681_expected_archives()


def test_list_doc_modules(monkeypatch):
    mock_doc_updates(monkeypatch)
    meta = MetadataFactory(doc_qt, doc_query=DocQuery(Version("6.8.1"), True))
    assert meta.request_type == "modules for doc"
    assert meta.getList() == DOC_681_MODULES
    assert MetadataFactory(doc_qt).fetch_doc_modules(Version("6.8.1")) == DOC_681_MODULES


@pytest.mark.parametrize(
    "command, expected",
    (
        ("list-doc 6.8.1", sorted(doc_681_expected_archives())),
        ("list-doc 6.8.1 --modules", DOC_681_MODULES),
        ("list-doc 6.8.1 -m", DOC_681_MODULES),
    ),
)
def test_list_doc_cli(monkeypatch, capsys, command: str, expected: List[str]):
    mock_doc_updates(monkeypatch)

    cli = Cli()
    assert 0 == cli.run(command.split())
    out, err = capsys.readouterr()
    assert not err
    assert out.strip().split() == expected


@pytest.mark.parametrize(
    "command, expect_err",
    (
        ("list-doc 6.7.3", "ERROR   : This aqt installs Qt 6.8.0 and newer; Qt 6.7.3 is older than that."),
        ("list-doc 5.15.2 --modules", "ERROR   : This aqt installs Qt 6.8.0 and newer; Qt 5.15.2 is older than that."),
    ),
)
def test_list_doc_old_qt(monkeypatch, capsys, command: str, expect_err: str):
    def _mock(*args, **kwargs):
        assert False, "Fetched metadata for a Qt that aqt does not install"

    monkeypatch.setattr(MetadataFactory, "fetch_http", _mock)

    cli = Cli()
    assert 1 == cli.run(command.split())
    out, err = capsys.readouterr()
    assert err.strip() == expect_err
