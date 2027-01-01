import hashlib
import json
import logging
import os
import re
from itertools import groupby
from pathlib import Path
from typing import Dict, Iterable, List, Set

import pytest

from aqt.archives import (
    ModuleToPackage,
    PackageUpdate,
    QtArchives,
    QtPackage,
    SrcDocExamplesArchives,
    ToolArchives,
    Updates,
)
from aqt.exceptions import (
    ArchiveConnectionError,
    ArchiveDownloadError,
    ArchiveListError,
    ChecksumDownloadFailure,
    ChecksumNotOnServer,
    CliInputError,
    FileNotOnServer,
    MissingChecksumError,
    NoPackageFound,
)
from aqt.helper import Settings
from aqt.metadata import Version


@pytest.fixture(autouse=True)
def setup():
    Settings.load_settings(os.path.join(os.path.dirname(__file__), "data", "settings.ini"))


@pytest.mark.parametrize(
    "os_name, version, arch, datafile",
    [
        ("windows", "5.15.0", "win64_msvc2019_64", "windows-5150-update.xml"),
        ("windows", "5.15.0", "win64_mingw81", "windows-5150-update.xml"),
        ("windows", "5.14.0", "win64_mingw73", "windows-5140-update.xml"),
    ],
)
def test_parse_update_xml(monkeypatch, os_name, version, arch, datafile):
    def _mock(self, url):
        return (Path(__file__).parent / "data" / datafile).read_text("utf-8")

    monkeypatch.setattr(QtArchives, "_download_update_xml", _mock)

    qt_archives = QtArchives(os_name, "desktop", version, arch, Settings.baseurl)
    assert qt_archives.archives is not None

    # Get packages with all extra modules
    qt_archives_all_modules = QtArchives(
        os_name,
        "desktop",
        version,
        arch,
        base="https://example.com/",
        modules=["all"],
        all_extra=True,
    )
    assert qt_archives_all_modules.archives is not None

    # Extract all urls
    url_list = [item.archive_path for item in qt_archives.archives]
    url_all_modules_list = [item.archive_path for item in qt_archives_all_modules.archives]

    # Check the difference list contains only extra modules urls for target specified
    list_diff = [item for item in url_all_modules_list if item not in url_list]
    unwanted_targets = [item for item in list_diff if arch not in item]

    # Assert if list_diff contains urls without target specified
    assert unwanted_targets == []


@pytest.fixture()
def corrupt_xmlfile():
    return "<UnclosedTag></SomeOtherTag>"


@pytest.mark.parametrize(
    "archives_class, init_args",
    (
        (QtArchives, ("mac", "desktop", "1.2.3", "clang", Settings.baseurl)),
        (ToolArchives, ("mac", "desktop", "tools_qtifw", Settings.baseurl)),
    ),
)
def test_qtarchive_parse_corrupt_xmlfile(monkeypatch, corrupt_xmlfile, archives_class, init_args):
    monkeypatch.setattr("aqt.archives.getUrl", lambda *args, **kwargs: corrupt_xmlfile)
    monkeypatch.setattr(
        "aqt.archives.get_hash", lambda *args, **kwargs: hashlib.sha256(bytes(corrupt_xmlfile, "utf-8")).hexdigest()
    )

    with pytest.raises(ArchiveListError) as error:
        archives_class(*init_args)
    assert error.type == ArchiveListError
    assert format(error.value) == "Downloaded metadata is corrupted. mismatched tag: line 1, column 15"


@pytest.mark.parametrize(
    "arch, requested_module_names, has_nonexistent_modules",
    (
        ("win32_mingw73", ("qtlottie", "qtcharts"), False),
        ("win32_mingw73", ("all",), False),
        ("win32_msvc2017", ("debug_info", "qtwebengine"), False),
        ("win64_mingw73", ("qtlottie", "qtcharts"), False),
        ("win64_msvc2015_64", ("debug_info", "qtnetworkauth"), False),
        ("win64_msvc2017_64", ("debug_info", "qtwebengine"), False),
        ("win64_msvc2017_64", ("all",), False),
        ("win32_mingw73", ("debug_info", "qtwebengine"), True),
        ("win64_mingw73", ("debug_info", "qtwebengine"), True),
        ("win64_msvc2015_64", ("qtwebengine", "nonexistent"), True),
    ),
)
def test_qt_archives_modules(monkeypatch, arch, requested_module_names, has_nonexistent_modules: bool):
    def _mock(self, *args):
        return (Path(__file__).parent / "data" / "windows-5140-update.xml").read_text("utf-8")

    monkeypatch.setattr(QtArchives, "_download_update_xml", _mock)

    expect_json = json.loads((Path(__file__).parent / "data" / "windows-5140-expect.json").read_text("utf-8"))
    expected = expect_json["modules_metadata_by_arch"][arch]
    base_expected = expect_json["qt_base_pkgs_by_arch"][arch]

    os_name, target, base, version = "windows", "desktop", "https://example.com", Version("5.14.0")
    qt_base = "QT-BASE"

    def locate_module_data(haystack: Iterable[Dict[str, str]], name: str) -> Dict[str, str]:
        if name == qt_base:
            return base_expected
        for mod_meta in haystack:
            if mod_meta["Name"] == f"qt.qt5.5140.{name}.{arch}":
                return mod_meta
        return {}

    def verify_qt_package_stride(pkgs: Iterable[QtPackage], expect: Dict[str, str]):
        # https://download.qt.io/online/qtsdkrepository/windows_x86/desktop/qt5_5140/
        # qt.qt5.5140.qtcharts.win32_mingw73/5.14.0-0-202108190846qtcharts-windows-win32_mingw73.7z

        url_begin = "online/qtsdkrepository/windows_x86/desktop/qt5_5140"
        expected_archive_url_pattern = re.compile(
            r"^" + re.escape(url_begin) + "/(" + expect["Name"] + ")/" + re.escape(expect["Version"]) + r"(.+\.7z)$"
        )

        expected_7z_files = set(expect["DownloadableArchives"])
        for pkg in pkgs:
            if not expect["Description"]:
                assert not pkg.package_desc
            else:
                assert pkg.package_desc == expect["Description"]
            url_match = expected_archive_url_pattern.match(pkg.archive_path)
            assert url_match
            mod_name, archive_name = url_match.groups()
            assert pkg.archive == archive_name
            assert archive_name in expected_7z_files
            expected_7z_files.remove(archive_name)
        assert len(expected_7z_files) == 0, "Actual number of packages was fewer than expected"

    if has_nonexistent_modules:
        expect_help = [f"Please use 'aqt list-qt {os_name} {target} --modules {version} <arch>' to show modules available."]
        for unexpected_module in requested_module_names:
            with pytest.raises(NoPackageFound) as e:
                mod_names = ("qtcharts", unexpected_module)
                QtArchives(os_name, target, str(version), arch, base, modules=mod_names)
            assert e.type == NoPackageFound
            assert unexpected_module in str(e.value), "Message should include the missing module"
            assert e.value.suggested_action == expect_help
        return

    is_all_modules = "all" in requested_module_names
    qt_pkgs = QtArchives(
        os_name, target, str(version), arch, base, modules=requested_module_names, all_extra=is_all_modules
    ).archives

    if is_all_modules:
        requested_module_names = [module["Name"].split(".")[-2] for module in expected]

    unvisited_modules = {*requested_module_names, qt_base}

    # This assumes that qt_pkgs are in a specific order
    for pkg_update_name, qt_packages in groupby(qt_pkgs, lambda x: x.pkg_update_name):
        match = re.match(r"^qt\.qt5\.5140(\.addons\.\w+|\.\w+|)\." + arch + r"$", pkg_update_name)
        assert match, f"QtArchive includes package named '{pkg_update_name}' with unexpected naming convention"
        mod_name = match.group(1)
        mod_name = mod_name[1:] if mod_name else qt_base
        assert mod_name in unvisited_modules
        unvisited_modules.remove(mod_name)
        expected_meta = locate_module_data(expected, mod_name)
        qt_packages = list(qt_packages)
        verify_qt_package_stride(qt_packages, expected_meta)
        # Every archive says which module it is part of, and how many archives its package has
        for qt_package in qt_packages:
            assert qt_package.module == ("" if mod_name == qt_base else mod_name.split(".")[-1])
            assert qt_package.archives_of_package == len(qt_packages)

    assert len(unvisited_modules) == 0, f"Failed to produce packages for {unvisited_modules}"


@pytest.mark.parametrize(
    "tool_name, tool_variant_name, is_expect_fail",
    (
        ("tools_qtcreator", "qt.tools.qtcreator", False),
        ("tools_qtcreator", "qt.tools.qtcreatordbg", False),
        ("tools_qtcreator", "qt.tools.qtcreatordev", False),
        ("tools_qtcreator", "qt.tools.qtifw", True),
        ("tools_qtdesignstudio", "qt.tools.qtdesignstudio", False),
    ),
)
def test_tools_variants(monkeypatch, tool_name, tool_variant_name, is_expect_fail: bool):
    host, target, base = "mac", "desktop", "https://example.com"
    datafile = f"{host}-{target}-{tool_name}"

    def _mock(self, *args):
        return (Path(__file__).parent / "data" / f"{datafile}-update.xml").read_text("utf-8")

    monkeypatch.setattr(QtArchives, "_download_update_xml", _mock)

    if is_expect_fail:
        expect_help = [f"Please use 'aqt list-tool {host} {target} {tool_name}' to show tool variants available."]
        with pytest.raises(NoPackageFound) as e:
            ToolArchives(host, target, tool_name, base, arch=tool_variant_name)
        assert e.type == NoPackageFound
        assert tool_variant_name in str(e.value), "Message should include the missing variant"
        assert e.value.suggested_action == expect_help
        return

    expect_json = json.loads((Path(__file__).parent / "data" / f"{datafile}-expect.json").read_text("utf-8"))
    try:
        expect = next(x for x in expect_json["variants_metadata"] if x["Name"] == tool_variant_name)
    except StopIteration:
        raise Exception("Wrong test data.")
    expected_7z_files = set(expect["DownloadableArchives"])
    qt_pkgs = ToolArchives(host, target, tool_name, base, arch=tool_variant_name).archives
    url_begin = f"online/qtsdkrepository/mac_x64/{target}/{tool_name}"
    expected_archive_url_pattern = re.compile(
        r"^" + re.escape(url_begin) + "/(" + expect["Name"] + ")/" + re.escape(expect["Version"]) + r"(.+\.7z)$"
    )

    for pkg in qt_pkgs:
        if not expect["Description"]:
            assert not pkg.package_desc
        else:
            assert pkg.package_desc == expect["Description"]
        url_match = expected_archive_url_pattern.match(pkg.archive_path)
        assert url_match
        actual_variant_name, archive_name = url_match.groups()
        assert actual_variant_name == tool_variant_name
        assert pkg.archive == archive_name
        assert archive_name in expected_7z_files
        expected_7z_files.remove(archive_name)
    assert len(expected_7z_files) == 0, f"Failed to produce QtPackages for {expected_7z_files}"


def to_xml(package_updates: Iterable[Dict]) -> str:
    def wrap(tag: str, content: str, is_multiline: bool = True):
        newline = "\n" if is_multiline else ""
        return f"<{tag}>{newline}{content}{newline}</{tag}>"

    return wrap(
        "Updates",
        "\n".join(
            [
                wrap("PackageUpdate", "\n".join([wrap(key, value, False) for key, value in pu.items()]))
                for pu in package_updates
            ]
        ),
    )


# Test the helper class
def test_module_to_package():
    qt_base_names = ["qt.999.clang", "qt9.999.clang", "qt9.999.addon.clang"]
    qtcharts_names = ["qt.qt6.620.addons.qtcharts.arch", "qt.qt6.620.qtcharts.arch", "qt.620.addons.qtcharts.arch"]

    mapping = ModuleToPackage({"qt_base": qt_base_names})
    for package_name in qt_base_names:
        assert mapping.has_package(package_name), "Package must exist in reverse mapping"
    mapping.add("qtcharts", qtcharts_names)
    for package_name in qtcharts_names:
        assert mapping.has_package(package_name), "Package must exist in reverse mapping"
    assert mapping.has_package(qt_base_names[0]), "Mapping for existing packages must remain unaffected"

    mapping.remove_module_for_package(qt_base_names[0])
    for package_name in qt_base_names:
        assert not mapping.has_package(package_name), "None of the qt_base packages may remain after removal"
    assert len(mapping) == 1, "There must be one remaining module name"

    mapping.remove_module_for_package(qtcharts_names[2])
    for package_name in qtcharts_names:
        assert not mapping.has_package(package_name), "None of the qtcharts packages may remain after removal"
    assert len(mapping) == 0, "There must be no remaining module names"


qt_5140_xml_weird_module = """
<Updates>
 <PackageUpdate>
  <Name>qt.qt5.5140.qtcharts.win32_mingw73</Name>
  <DisplayName>Qt Charts</DisplayName>
  <Description>blah blah blah</Description>
  <Version>5.14.0-0-201912110700</Version>
  <ReleaseDate>2019-12-11</ReleaseDate>
  <Dependencies>qt.qt5.5140.doc.qtcharts, qt.qt5.5140.examples.qtcharts</Dependencies>
  <AutoDependOn/>
  <DownloadableArchives>weird-qtcharts.7z</DownloadableArchives>
  <UpdateFile CompressedSize="791213" OS="Any" UncompressedSize="8196243"/>
 </PackageUpdate>
 <PackageUpdate>
  <Name>qt.qt5.5140.win32_mingw73</Name>
  <DisplayName>Mingw 32-bit</DisplayName>
  <Description>blah blah blah</Description>
  <Version>5.14.0-0-201912110700</Version>
  <ReleaseDate>2019-12-11</ReleaseDate>
  <Dependencies>qt.tools.qtcreator, qt.qt5.5140.doc, qt.qt5.5140.examples</Dependencies>
  <AutoDependOn/>
  <DownloadableArchives>qtbase-mingw.7z, other-mingw.7z</DownloadableArchives>
  <UpdateFile CompressedSize="81303586" OS="Any" UncompressedSize="540178217"/>
 </PackageUpdate>
 <PackageUpdate>
  <Name>qt.qt5.5140.debug_info.win32_mingw73</Name>
  <DisplayName>Desktop Mingw 32-bit debug information files</DisplayName>
  <Description>Qt 5.14.0 debug information files for Desktop Mingw 32-bit</Description>
  <Version>5.14.0-0-201912110700</Version>
  <ReleaseDate>2019-12-11</ReleaseDate>
  <AutoDependOn>qt.qt5.5140.debug_info, qt.qt5.5140.win32_mingw73</AutoDependOn>
  <Dependencies>qt.qt5.5140.win32_mingw73</Dependencies>
  <DownloadableArchives>qtbase-debug_info.7z, weird-debug_info.7z, somethingELSE-debug_info.7z</DownloadableArchives>
  <UpdateFile CompressedSize="459720623" OS="Any" UncompressedSize="3579147640"/>
 </PackageUpdate>
</Updates>
"""
qt_doc_5152_xml_weird_module = """
<Updates>
 <PackageUpdate>
  <Name>qt.qt5.5152.doc.qtcharts</Name>
  <DisplayName>Documentation for Qt 5.15.2 GPLv3 components (QtCharts)</DisplayName>
  <Description>Documentation for Qt 5.15.2 GPLv3 components (QtCharts)</Description>
  <Version>5.15.2-0-202011130724</Version>
  <ReleaseDate>2020-11-13</ReleaseDate>
  <DownloadableArchives>weird-qtcharts-docs.7z</DownloadableArchives>
  <UpdateFile UncompressedSize="16802053" OS="Any" CompressedSize="8714357"/>
 </PackageUpdate>
 <PackageUpdate>
  <Name>qt.qt5.5152.doc</Name>
  <DisplayName>Qt 5.15.2 Documentation</DisplayName>
  <Description>Qt 5.15.2 documentation</Description>
  <Version>5.15.2-0-202011130724</Version>
  <ReleaseDate>2020-11-13</ReleaseDate>
  <Dependencies>qt.tools</Dependencies>
  <DownloadableArchives>tqtc-docs.7z, other-docs.7z</DownloadableArchives>
  <UpdateFile UncompressedSize="402906410" OS="Any" CompressedSize="134528625"/>
 </PackageUpdate>
</Updates>
"""
qt_doc_5152_xml_no_archives = """
<Updates>
 <PackageUpdate>
  <Name>qt.qt5.5152.doc.qtcharts</Name>
  <DisplayName>Documentation for Qt 5.15.2 GPLv3 components (QtCharts)</DisplayName>
  <Description>Documentation for Qt 5.15.2 GPLv3 components (QtCharts)</Description>
  <Version>5.15.2-0-202011130724</Version>
  <ReleaseDate>2020-11-13</ReleaseDate>
  <Dependencies>lots.of.stuff</Dependencies>
  <DownloadableArchives/>
 </PackageUpdate>
 <PackageUpdate>
  <Name>qt.qt5.5152.doc</Name>
  <DisplayName>Qt 5.15.2 Documentation</DisplayName>
  <Description>Qt 5.15.2 documentation</Description>
  <Version>5.15.2-0-202011130724</Version>
  <ReleaseDate>2020-11-13</ReleaseDate>
  <Dependencies>lots.more.stuff</Dependencies>
  <DownloadableArchives></DownloadableArchives>
 </PackageUpdate>
</Updates>
"""
qt_example_5152_xml_module = """
<Updates>
<PackageUpdate>
<Name>qt.qt5.5152.examples</Name>
<DisplayName>Qt 5.15.2 Examples</DisplayName>
<Description>Qt 5.15.2 Examples</Description>
<Version>5.15.2-0-202011130614</Version>
<ReleaseDate>2020-11-13</ReleaseDate>
<Dependencies>qt.tools</Dependencies>
<Virtual>true</Virtual>
<SortingPriority>1</SortingPriority>
<DownloadableArchives>tqtc-qt5-examples.7z, qtbase-examples.7z, qtdoc-examples.7z</DownloadableArchives>
<UpdateFile OS="Any" UncompressedSize="150199927" CompressedSize="112808235"/>
<SHA1>8bb69229612cc0ff129e854a9fa9834731fd584d</SHA1>
</PackageUpdate>
<PackageUpdate>
<Name>qt.qt5.5152.examples.qtcharts</Name>
<DisplayName>Examples for Qt 5.15.2 GPLv3 components (QtCharts)</DisplayName>
<Description>Examples for Qt 5.15.2 GPLv3 components (QtCharts)</Description>
<Version>5.15.2-0-202011130614</Version>
<ReleaseDate>2020-11-13</ReleaseDate>
<Virtual>true</Virtual>
<SortingPriority>1</SortingPriority>
<DownloadableArchives>qtcharts-examples.7z</DownloadableArchives>
<UpdateFile OS="Any" UncompressedSize="529204" CompressedSize="52228"/>
<SHA1>b40e53660ad4762c4867a4ebf9945029e988c01b</SHA1>
</PackageUpdate>
</Updates>
"""


def make_qt_archives(subarchives, modules, is_include_base) -> QtArchives:
    return QtArchives(
        "mac",
        "desktop",
        "5.14.0",
        "win32_mingw73",
        "www.example.com",
        subarchives,
        modules,
        "all" in modules,
        is_include_base,
    )


def make_doc_archives(subarchives, modules, is_include_base) -> SrcDocExamplesArchives:
    return SrcDocExamplesArchives(
        flavor="doc",
        os_name="mac",
        target="desktop",
        version="5.15.2",
        base="www.example.com",
        subarchives=subarchives,
        modules=modules,
        all_extra="all" in modules,
        is_include_base_package=is_include_base,
    )


def make_example_archives(subarchives, modules, is_include_base) -> SrcDocExamplesArchives:
    return SrcDocExamplesArchives(
        flavor="examples",
        os_name="linux",
        target="desktop",
        version="5.15.2",
        base="www.example.com",
        subarchives=subarchives,
        modules=modules,
        all_extra="all" in modules,
        is_include_base_package=is_include_base,
    )


@pytest.mark.parametrize(
    "subarchives, modules, is_include_base, xml, make_archives_fn, expect_archives",
    (
        (["qtbase"], [], True, qt_5140_xml_weird_module, make_qt_archives, {"qtbase-mingw.7z"}),
        # --archives should apply to debug_info and base, but not qtcharts module
        (
            ["qtbase"],
            ["all"],
            True,
            qt_5140_xml_weird_module,
            make_qt_archives,
            {"qtbase-mingw.7z", "qtbase-debug_info.7z", "weird-qtcharts.7z"},
        ),
        # don't allow archives from debug_info
        (
            ["qtbase"],
            ["qtcharts"],
            True,
            qt_5140_xml_weird_module,
            make_qt_archives,
            {"qtbase-mingw.7z", "weird-qtcharts.7z"},
        ),
        # don't include anything from base module
        (["qtbase"], [], False, qt_5140_xml_weird_module, make_qt_archives, set()),
        # --archives should apply to debug_info
        (
            ["qtbase"],
            ["all"],
            False,
            qt_5140_xml_weird_module,
            make_qt_archives,
            {"qtbase-debug_info.7z", "weird-qtcharts.7z"},
        ),
        # don't allow archives from debug_info
        (["qtbase"], ["qtcharts"], False, qt_5140_xml_weird_module, make_qt_archives, {"weird-qtcharts.7z"}),
        (["tqtc"], [], True, qt_doc_5152_xml_weird_module, make_doc_archives, {"tqtc-docs.7z"}),
        (
            ["tqtc"],
            ["all"],
            True,
            qt_doc_5152_xml_weird_module,
            make_doc_archives,
            {"tqtc-docs.7z", "weird-qtcharts-docs.7z"},
        ),
        (
            ["tqtc"],
            ["qtcharts"],
            True,
            qt_doc_5152_xml_weird_module,
            make_doc_archives,
            {"tqtc-docs.7z", "weird-qtcharts-docs.7z"},
        ),
        (["tqtc"], [], False, qt_doc_5152_xml_weird_module, make_doc_archives, set()),
        (["tqtc"], ["all"], False, qt_doc_5152_xml_weird_module, make_doc_archives, {"weird-qtcharts-docs.7z"}),
        (["tqtc"], ["qtcharts"], False, qt_doc_5152_xml_weird_module, make_doc_archives, {"weird-qtcharts-docs.7z"}),
        (["qtdoc"], ["qtcharts"], False, qt_example_5152_xml_module, make_example_archives, {"qtcharts-examples.7z"}),
        ([], [], True, qt_doc_5152_xml_no_archives, make_doc_archives, set()),
    ),
)
def test_archives_weird_module_7z_name(
    monkeypatch,
    subarchives: List[str],
    modules: List[str],
    is_include_base: bool,
    xml: str,
    make_archives_fn,
    expect_archives: Set[str],
):
    monkeypatch.setattr("aqt.archives.getUrl", lambda *args: xml)
    monkeypatch.setattr("aqt.archives.get_hash", lambda *args, **kwargs: hashlib.sha256(bytes(xml, "utf-8")).hexdigest())

    qt_archives = make_archives_fn(subarchives, modules, is_include_base)
    archives = {pkg.archive for pkg in qt_archives.archives}
    assert archives == expect_archives
    # A package counts the archives the install takes, so a Qt installed with --archives
    # counts as installed for list-installed
    if make_archives_fn is make_qt_archives:
        for pkg in qt_archives.archives:
            if pkg.archive == "qtbase-mingw.7z":
                assert pkg.archives_of_package == 1


def test_module_of_a_package_nobody_named(monkeypatch):
    monkeypatch.setattr("aqt.archives.getUrl", lambda *args: qt_5140_xml_weird_module)
    monkeypatch.setattr(
        "aqt.archives.get_hash",
        lambda *args, **kwargs: hashlib.sha256(bytes(qt_5140_xml_weird_module, "utf-8")).hexdigest(),
    )
    qt_archives = make_qt_archives([], ["all"], True)

    def module_of(name: str) -> str:
        update = PackageUpdate(name, "", "", "5.14.0-0-1", [], [], "")
        return qt_archives._module_of(update, ModuleToPackage({}))

    assert module_of("qt.qt5.5140.win32_mingw73") == ""
    assert module_of("qt.qt5.5140.qtcharts.win32_mingw73") == "qtcharts"
    assert module_of("qt.qt5.5140.addons.qtcharts.win32_mingw73") == "qtcharts"
    assert module_of("qt.qt5.5140.debug_info.win32_mingw73") == "debug_info"
    # The debug files of an add-on are a module of their own, named as list-qt names it
    assert module_of("qt.qt5.5140.addons.qt3d.debug_information.win32_mingw73") == "qt3d.debug_information"
    assert module_of("extensions.qtpdf.5140.win32_mingw73") == "qtpdf"


@pytest.mark.parametrize(
    "in_file,expect_out_file",
    [
        ("windows-5140-update.xml", "windows-5140-expect.json"),
    ],
)
def test_parse_updates(in_file: str, expect_out_file: str):
    xml = (Path(__file__).parent / "data" / in_file).read_text("utf-8")
    expect_all = json.loads((Path(__file__).parent / "data" / expect_out_file).read_text("utf-8"))
    base = ""
    architectures = expect_all["architectures"]
    update_xml = Updates.fromstring(base, xml)
    expect_metadata = expect_all["modules_metadata_by_arch"]
    for arch in architectures:
        expect_update = expect_metadata[arch]
        updates = update_xml.get_from(arch, True)
        for entry in updates:
            for expect in expect_update:
                if expect["Name"] == entry.name:
                    assert entry.full_version == expect["Version"]
                    assert entry.description == expect["Description"]
                    count = 0
                    for item in entry.downloadable_archives:
                        count += 1
                        assert item in expect["DownloadableArchives"]
                    assert count == len(expect["DownloadableArchives"])


@pytest.mark.parametrize(
    "qt_version, modules, message",
    [
        ("6.11.1", ["qtpdf@6.140.0"], "not supported"),
        ("6.12.0", ["qtdummyext@6.140.0"], "not supported"),
        ("6.12.0", ["qtcharts@6.140.0"], "not supported"),
        ("6.12.0", ["qtpdf@6.140.0", "qtpdf@6.150.0"], "multiple versions"),
        *[
            ("6.12.0", [f"qtpdf@{version}"], "Invalid extension version")
            for version in ["", "6.140", "6.140.0@6.150.0", "7.140.0", "6.140.10", "6.140.0-beta", "6.140.0+build"]
        ],
    ],
)
def test_extension_request_syntax(monkeypatch, qt_version, modules, message):
    from aqt.exceptions import CliInputError

    def unexpected_download(*args, **kwargs):
        pytest.fail("Invalid extension syntax must fail before downloading metadata")

    monkeypatch.setattr(QtArchives, "_download_update_xml", unexpected_download)
    with pytest.raises(CliInputError, match=message):
        QtArchives("windows", "desktop", qt_version, "win64_msvc2022_64", Settings.baseurl, modules=modules)


@pytest.mark.parametrize(
    "modules, all_extra, expected, discovery",
    [
        (["qtpdf@6.140.0"], False, {"qtpdf": "61400"}, set()),
        (["qtpdf"], False, {"qtpdf": "61500"}, {"qtpdf"}),
        (["qtwebengine", "qtpdf@6.140.0"], False, {"qtpdf": "61400", "qtwebengine": "61500"}, {"qtwebengine"}),
        (["qtpdf", "qtpdf@6.140.0"], False, {"qtpdf": "61400"}, set()),
        (["qtpdf@6.140.0", "qtpdf@6.140.0"], False, {"qtpdf": "61400"}, set()),
        (["all"], True, {"qtpdf": "61500", "qtwebengine": "61500"}, {"qtpdf", "qtwebengine"}),
        (["all", "qtpdf@6.140.0"], True, {"qtpdf": "61400", "qtwebengine": "61500"}, {"qtwebengine"}),
        ([], False, {}, set()),
    ],
)
def test_install_versioned_extensions(monkeypatch, modules, all_extra, expected, discovery):
    from aqt.metadata import MetadataFactory

    arch = "win64_msvc2022_64"
    discovered = []
    downloads = []

    def fetch_http(self, url, is_check_hash=True):
        assert self.base_url == "https://example.com/qt"
        assert not is_check_hash
        extension = url.split("/")[-3]
        assert extension in discovery
        discovered.append(extension)
        # Numeric ordering must win over lexicographic ordering (6.99.0 vs 6.150.0).
        return "".join(f'<a href="{v}/">{v}/</a>' for v in ["6990", "61400", "61500", "61500_backup", "71500"])

    def download(self, url, silent=False):
        downloads.append(url)
        if "/extensions/" not in url:
            name = f"qt.qt6.6120.{arch}"
        else:
            ext, qt_version, ext_version, ext_arch, filename = url.split("/")[-5:]
            assert qt_version == "6120"
            assert ext_version == expected[ext]
            assert ext_arch == "msvc2022_64"
            name = f"extensions.{ext}.6120.{ext_version}.{arch}"
        return f"""<Updates><PackageUpdate>
          <Name>{name}</Name><Version>6.12.0-123</Version>
          <Description>Test package</Description><DownloadableArchives>test.7z</DownloadableArchives>
        </PackageUpdate></Updates>"""

    monkeypatch.setattr(MetadataFactory, "fetch_http", fetch_http)
    monkeypatch.setattr(QtArchives, "_download_update_xml", download)
    archives = QtArchives(
        "windows", "desktop", "6.12.0", arch, "https://example.com/qt", modules=modules, all_extra=all_extra
    ).get_packages()
    assert set(discovered) == discovery
    assert len(discovered) == len(discovery)
    assert len(downloads) == len(expected) + 1
    assert len(archives) == len(expected) + 1
    for ext, version in expected.items():
        package_name = f"extensions.{ext}.6120.{version}.{arch}"
        package = next(p for p in archives if p.pkg_update_name == package_name)
        # An extension is recorded under its name alone, with or without a version asked for
        assert package.module == ext
        assert package.archive_path == (
            f"online/qtsdkrepository/windows_x86/extensions/{ext}/6120/{version}/msvc2022_64/"
            f"{package_name}/6.12.0-123test.7z"
        )


@pytest.mark.parametrize("module", ["qtpdf", "qtpdf@6.140.0", "qtsvg.debug_information"])
def test_install_a_module_beside_archives(monkeypatch, module):
    from aqt.metadata import QtRepoProperty

    root = "online/qtsdkrepository/linux_arm64"
    _FakeServer(
        monkeypatch,
        {
            f"{root}/desktop/qt6_6121/qt6_6121/Updates.xml": _updates(
                _package("qt.qt6.6121.linux_gcc_arm64", "qtbase-1.7z", "qtsvg-1.7z"),
                _package("qt.qt6.6121.addons.qtsvg.debug_information.linux_gcc_arm64", "qtsvg-debug-1.7z"),
            ),
            f"{root}/extensions/qtpdf/6121/": _listing("61400"),
            f"{root}/extensions/qtpdf/6121/61400/arm64/Updates.xml": _updates(
                _package("extensions.qtpdf.6121.61400.linux_gcc_arm64", "qtpdf-1.7z")
            ),
        },
    )
    monkeypatch.setattr(QtRepoProperty, "known_extensions", lambda version: {"qtpdf": Version("6.12.0")})
    # install-qt adds the names of --modules to --archives
    archives = QtArchives(
        "linux_arm64",
        "desktop",
        "6.12.1",
        "linux_gcc_arm64",
        Settings.baseurl,
        subarchives=["qtbase", module],
        modules=[module],
    )
    assert {package.module for package in archives.get_packages()} == {"", module.split("@")[0]}
    assert {package.name for package in archives.get_packages() if not package.module} == {"qtbase"}


@pytest.mark.parametrize("threshold", [None, Version("6.14.0")])
@pytest.mark.parametrize("qualified", [False, True])
def test_install_unversioned_extension(monkeypatch, threshold, qualified):
    from aqt.exceptions import CliInputError
    from aqt.metadata import MetadataFactory, QtRepoProperty

    monkeypatch.setattr(QtRepoProperty, "known_extensions", lambda version: {"qtdummyext": threshold})

    def no_discovery(*args, **kwargs):
        pytest.fail("Unversioned extensions must not trigger version discovery")

    def download(self, url, silent=False):
        assert not qualified, "Invalid version specifier should fail before downloading metadata"
        if "/extensions/" not in url:
            return "<Updates/>"
        assert url.endswith("/extensions/qtdummyext/6120/msvc2022_64/Updates.xml")
        return """<Updates><PackageUpdate>
            <Name>extensions.qtdummyext.6120.win64_msvc2022_64</Name>
            <Version>6.12.0</Version><DownloadableArchives>dummy.7z</DownloadableArchives>
        </PackageUpdate></Updates>"""

    monkeypatch.setattr(MetadataFactory, "fetch_extension_versions", no_discovery)
    monkeypatch.setattr(QtArchives, "_download_update_xml", download)
    args = ("windows", "desktop", "6.12.0", "win64_msvc2022_64", Settings.baseurl)
    if qualified:
        with pytest.raises(CliInputError, match="not supported"):
            QtArchives(*args, modules=["qtdummyext@6.140.0"], is_include_base_package=False)
    else:
        archives = QtArchives(*args, modules=["qtdummyext"], is_include_base_package=False).get_packages()
        assert len(archives) == 1
        assert archives[0].pkg_update_name == "extensions.qtdummyext.6120.win64_msvc2022_64"


@pytest.mark.parametrize("missing", ["index", "versions", "architecture"])
@pytest.mark.parametrize("qualified", [False, True])
def test_missing_extension_version(monkeypatch, missing, qualified):
    from aqt.metadata import MetadataFactory

    def fetch_versions(*args):
        assert not qualified, "Explicit versions do not require directory discovery"
        if missing == "index":
            raise FileNotOnServer("Missing directory listing")
        return {} if missing == "versions" else {Version("6.140.0"): "61400"}

    def download(self, url, silent=False):
        if "/extensions/" in url:
            assert "/61400/" in url, "Never fall back to stale unversioned metadata"
        return "<Updates/>"

    monkeypatch.setattr(MetadataFactory, "fetch_extension_versions", fetch_versions)
    monkeypatch.setattr(QtArchives, "_download_update_xml", download)
    with pytest.raises(NoPackageFound, match="qtpdf"):
        QtArchives(
            "windows",
            "desktop",
            "6.12.0",
            "win64_msvc2022_64",
            Settings.baseurl,
            modules=["qtpdf@6.140.0" if qualified else "qtpdf"],
            is_include_base_package=False,
        )


def _no_checksum(*args, **kwargs):
    raise ChecksumNotOnServer("Failed to download checksum")


def _no_file(url, *args, **kwargs):
    raise FileNotOnServer(f"Failed to retrieve file at {url}\nServer response code: 404, reason: Not Found")


@pytest.fixture()
def windows_5140_xml():
    return (Path(__file__).parent / "data" / "windows-5140-update.xml").read_text("utf-8")


@pytest.fixture()
def allow_missing_hash():
    Settings.set_allow_missing_hash_for_session(True)
    yield
    Settings.set_allow_missing_hash_for_session(False)


@pytest.mark.parametrize(
    "archives_class, init_args",
    (
        (QtArchives, ("windows", "desktop", "5.14.0", "win64_mingw73", Settings.baseurl)),
        (ToolArchives, ("windows", "desktop", "tools_qtifw", Settings.baseurl)),
    ),
)
def test_update_xml_without_checksum_is_an_error(monkeypatch, windows_5140_xml, archives_class, init_args):
    monkeypatch.setattr("aqt.archives.getUrl", lambda *args, **kwargs: windows_5140_xml)
    monkeypatch.setattr("aqt.archives.get_hash", _no_checksum)

    with pytest.raises(MissingChecksumError) as error:
        archives_class(*init_args)
    assert "could not be downloaded, so the file cannot be checked" in format(error.value)
    assert "--UNSAFE-allow-missing-hash" in format(error.value)


def test_update_xml_without_checksum_with_the_flag(monkeypatch, caplog, windows_5140_xml, allow_missing_hash):
    monkeypatch.setattr("aqt.archives.getUrl", lambda *args, **kwargs: windows_5140_xml)
    monkeypatch.setattr("aqt.archives.get_hash", _no_checksum)

    qt_archives = QtArchives("windows", "desktop", "5.14.0", "win64_mingw73", Settings.baseurl)
    assert qt_archives.archives
    assert "without a check: its checksum could not be downloaded" in caplog.text


def test_missing_update_xml_without_checksum_is_an_unknown_version(monkeypatch):
    monkeypatch.setattr("aqt.archives.getUrl", _no_file)
    monkeypatch.setattr("aqt.archives.get_hash", _no_checksum)

    with pytest.raises(ArchiveListError) as error:
        QtArchives("windows", "desktop", "5.16.0", "win64_mingw73", Settings.baseurl)
    assert format(error.value).startswith("Failed to locate XML data for Qt version '5.16.0'.")


def test_probed_update_xml_without_checksum(monkeypatch, windows_5140_xml):
    monkeypatch.setattr("aqt.archives.getUrl", lambda *args, **kwargs: windows_5140_xml)
    monkeypatch.setattr("aqt.archives.get_hash", lambda *args, **kwargs: b"")
    qt_archives = QtArchives("windows", "desktop", "5.14.0", "win64_mingw73", Settings.baseurl)

    # A probe, such as for an extension, refuses a file that exists without a checksum
    monkeypatch.setattr("aqt.archives.get_hash", _no_checksum)
    with pytest.raises(MissingChecksumError):
        qt_archives._download_update_xml("online/qtsdkrepository/some/Updates.xml", silent=True)

    # and finds nothing where the file does not exist
    monkeypatch.setattr("aqt.archives.getUrl", _no_file)
    assert qt_archives._download_update_xml("online/qtsdkrepository/some/Updates.xml", silent=True) is None


def test_doc_archives_unknown_archive_raises(monkeypatch):
    monkeypatch.setattr("aqt.archives.getUrl", lambda *args: qt_doc_5152_xml_weird_module)
    monkeypatch.setattr(
        "aqt.archives.get_hash",
        lambda *args, **kwargs: hashlib.sha256(bytes(qt_doc_5152_xml_weird_module, "utf-8")).hexdigest(),
    )
    with pytest.raises(CliInputError) as error:
        make_doc_archives(["tqtc", "bogus_doc"], [], True)
    assert str(error.value).startswith("The documentation of Qt 5.15.2 has no archive named bogus_doc. Its archives are: ")
    assert "tqtc" in str(error.value)


def test_doc_archives_all_modules_records_module_name(monkeypatch):
    monkeypatch.setattr("aqt.archives.getUrl", lambda *args: qt_doc_5152_xml_weird_module)
    monkeypatch.setattr(
        "aqt.archives.get_hash",
        lambda *args, **kwargs: hashlib.sha256(bytes(qt_doc_5152_xml_weird_module, "utf-8")).hexdigest(),
    )
    doc_archives = make_doc_archives([], ["all"], True)
    by_archive = {pkg.archive: pkg.module for pkg in doc_archives.archives}
    assert by_archive["tqtc-docs.7z"] == ""
    assert by_archive["weird-qtcharts-docs.7z"] == "qtcharts"


def test_android_extension_arch_for_desktop_host(monkeypatch):
    xml = (Path(__file__).parent / "data" / "windows-5140-update.xml").read_text("utf-8")
    monkeypatch.setattr("aqt.archives.getUrl", lambda *args, **kwargs: xml)
    monkeypatch.setattr("aqt.archives.get_hash", lambda *args, **kwargs: hashlib.sha256(xml.encode()).hexdigest())
    monkeypatch.setattr(QtArchives, "_get_archives", lambda self: None)
    archives = QtArchives("linux", "android", "6.10.0", "android_arm64_v8a", Settings.baseurl)
    assert archives._compute_extension_arch("all_os") == "qt6_6100_arm64_v8a"


def _package(name: str, *archives: str) -> str:
    return (
        f"<PackageUpdate><Name>{name}</Name><Version>6.12.1-0</Version><Description>Test package</Description>"
        f"<DownloadableArchives>{', '.join(archives)}</DownloadableArchives></PackageUpdate>"
    )


def _updates(*packages: str) -> str:
    return "<Updates>" + "".join(packages) + "</Updates>"


def _listing(*folders: str) -> str:
    return "".join(f'<a href="{folder}/">{folder}/</a>' for folder in folders)


class _FakeServer:
    """Qt's server, holding the Updates.xml files and folder listings in `files`, which records what is read."""

    def __init__(self, monkeypatch, files: Dict[str, str]):
        from aqt.metadata import MetadataFactory, QtRepoProperty

        self.files = files
        self.read: List[str] = []
        monkeypatch.setattr(QtRepoProperty, "known_extensions", lambda version: {})
        monkeypatch.setattr(
            QtArchives, "_download_update_xml", lambda archives, url, silent=False: self.download(url, silent)
        )
        monkeypatch.setattr(MetadataFactory, "fetch_http", lambda factory, url, *args: self.fetch(url))

    def fetch(self, url: str) -> str:
        self.read.append(url)
        if url not in self.files:
            raise FileNotOnServer(f"Failed to retrieve file at {url}\nServer response code: 404, reason: Not Found")
        return self.files[url]

    def download(self, url: str, silent: bool):
        try:
            return self.fetch(url)
        except ArchiveDownloadError:
            if silent:
                return None
            raise


def _record_warnings(monkeypatch) -> List[str]:
    warnings: List[str] = []
    monkeypatch.setattr(logging.getLogger("aqt.archives"), "warning", lambda message, *args: warnings.append(message))
    return warnings


def _android_6121_server(monkeypatch, digits: str = "6121") -> _FakeServer:
    """Qt 6.12.1 for Android x86 and x86_64, which keep qtlocation and qt3d in repositories beside the main one."""
    root = f"online/qtsdkrepository/all_os/android/qt6_{digits}"
    files = {
        f"{root}/": _listing(*[f"qt6_{digits}_{abi}{m}" for abi in ("x86", "x86_64") for m in ("", "_qt3d", "_qtlocation")])
    }
    for abi in ("x86", "x86_64"):
        arch = f"android_{abi}"
        files[f"{root}/qt6_{digits}_{abi}/Updates.xml"] = _updates(
            _package(f"qt.qt6.{digits}.{arch}", "qtbase-1.7z", "qtsvg-1.7z"),
            _package(f"qt.qt6.{digits}.addons.qtpositioning.{arch}", "qtpositioning-1.7z"),
        )
        for module in ("qt3d", "qtlocation"):
            files[f"{root}/qt6_{digits}_{abi}_{module}/Updates.xml"] = _updates(
                _package(f"qt.qt6.{digits}.addons.{module}.{arch}", f"{module}-1.7z")
            )
    return _FakeServer(monkeypatch, files)


@pytest.mark.parametrize(
    "modules, all_extra, expected_modules, expected_repos",
    [
        (["qtpositioning"], False, {"", "qtpositioning"}, []),
        (["qt3d"], False, {"", "qt3d"}, ["qt3d"]),
        (["qtlocation", "qt3d"], False, {"", "qt3d", "qtlocation"}, ["qt3d", "qtlocation"]),
        (["all"], True, {"", "qt3d", "qtlocation", "qtpositioning"}, ["qt3d", "qtlocation"]),
    ],
)
def test_install_modules_in_split_repositories(monkeypatch, modules, all_extra, expected_modules, expected_repos):
    server = _android_6121_server(monkeypatch)
    archives = QtArchives(
        "all_os", "android", "6.12.1", "android_x86", Settings.baseurl, modules=modules, all_extra=all_extra
    ).get_packages()
    assert {package.module for package in archives} == expected_modules
    root = "online/qtsdkrepository/all_os/android/qt6_6121"
    for package in archives:
        repo = f"qt6_6121_x86_{package.module}" if package.module in ("qt3d", "qtlocation") else "qt6_6121_x86"
        assert package.archive_path.startswith(f"{root}/{repo}/qt.qt6.6121.")
    # The folder is listed only when a module is not in the main repository, and only the repository
    # of the module asked for is read, never one of x86_64, whose names start like those of x86
    assert (f"{root}/" in server.read) == bool(expected_repos)
    assert [url for url in server.read if "_q" in url] == [f"{root}/qt6_6121_x86_{m}/Updates.xml" for m in expected_repos]


def test_install_a_module_in_no_repository(monkeypatch):
    server = _android_6121_server(monkeypatch)
    with pytest.raises(NoPackageFound, match="nosuch"):
        QtArchives("all_os", "android", "6.12.1", "android_x86", Settings.baseurl, modules=["qt3d", "nosuch"])
    assert sum(url.endswith("/Updates.xml") for url in server.read) == 3


def test_install_split_modules_of_an_older_qt(monkeypatch):
    # Qt 6.12.0 keeps every module in its main repository, so its folder is never listed
    server = _android_6121_server(monkeypatch, digits="6120")
    with pytest.raises(NoPackageFound, match="qt3d"):
        QtArchives("all_os", "android", "6.12.0", "android_x86", Settings.baseurl, modules=["qt3d"])
    assert not any(url.endswith("/") for url in server.read)


def test_install_modules_when_split_repositories_cannot_be_listed(monkeypatch):
    server = _android_6121_server(monkeypatch)
    warnings = _record_warnings(monkeypatch)
    del server.files["online/qtsdkrepository/all_os/android/qt6_6121/"]
    archives = QtArchives("all_os", "android", "6.12.1", "android_x86", Settings.baseurl, modules=["all"], all_extra=True)
    assert {package.module for package in archives.get_packages()} == {"", "qtpositioning"}
    assert len(warnings) == 1 and "there is no such folder" in warnings[0]
    with pytest.raises(NoPackageFound, match="qt3d"):
        QtArchives("all_os", "android", "6.12.1", "android_x86", Settings.baseurl, modules=["qt3d"])


def _sources_6121_server(monkeypatch) -> _FakeServer:
    from aqt.metadata import QtRepoProperty

    repo = f"qt6_6121_{QtRepoProperty.sde_ext(Version('6.12.1'))}"
    root = "online/qtsdkrepository/all_os/qt"
    files = {
        f"{root}/": _listing("qt6_6120_unix_line_endings_src", repo, f"{repo}_qt3d", f"{repo}_qtlocation"),
        f"{root}/{repo}/Updates.xml": _updates(
            _package("qt.qt6.6121.src", "qtbase-everywhere-src-6.12.1.tar.xz", "qtsvg-everywhere-src-6.12.1.tar.xz"),
            _package("qt.qt6.6121.doc", "qtcore-documentation.tar.xz"),
            _package("qt.qt6.6121.examples", "qtbase-examples-6.12.1.7z"),
        ),
    }
    for module in ("qt3d", "qtlocation"):
        files[f"{root}/{repo}_{module}/Updates.xml"] = _updates(
            _package(f"qt.qt6.6121.src.{module}", f"{module}-everywhere-src-6.12.1.tar.xz"),
            _package(f"qt.qt6.6121.doc.{module}", f"{module}-documentation.tar.xz"),
            _package(f"qt.qt6.6121.examples.{module}", f"{module}-examples-6.12.1.7z"),
        )
    return _FakeServer(monkeypatch, files)


@pytest.mark.parametrize(
    "subarchives, expected",
    [
        (None, {"qtbase", "qtsvg", "qt3d", "qtlocation"}),
        (["qtbase", "qtlocation"], {"qtbase", "qtlocation"}),
    ],
)
def test_install_src_takes_the_sources_of_split_modules(monkeypatch, subarchives, expected):
    _sources_6121_server(monkeypatch)
    archives = SrcDocExamplesArchives("src", "all_os", "qt", "6.12.1", Settings.baseurl, subarchives=subarchives)
    assert {package.name for package in archives.get_packages()} == expected


@pytest.mark.parametrize("flavor", ["doc", "examples"])
@pytest.mark.parametrize(
    "modules, expected_modules, reads_split",
    [([], {""}, False), (["qtlocation"], {"", "qtlocation"}, True), (["all"], {"", "qt3d", "qtlocation"}, True)],
)
def test_install_doc_examples_of_split_modules(monkeypatch, flavor, modules, expected_modules, reads_split):
    server = _sources_6121_server(monkeypatch)
    archives = SrcDocExamplesArchives(
        flavor, "all_os", "qt", "6.12.1", Settings.baseurl, modules=modules, all_extra="all" in modules
    )
    assert {package.module for package in archives.get_packages()} == expected_modules
    assert ("online/qtsdkrepository/all_os/qt/" in server.read) == reads_split


@pytest.mark.parametrize(
    "subarchives, unknown",
    [
        (["qtbase", "qtsvg"], None),
        (["qtbase", "icu"], "icu"),
        (["icu", "qtbase", "nosuch", "icu"], "icu, nosuch"),
        # install-qt adds the names of --modules to --archives
        (["qtbase", "qtpositioning"], None),
    ],
)
def test_install_qt_stops_at_unknown_archives(monkeypatch, subarchives, unknown):
    _android_6121_server(monkeypatch)
    modules = ["qtpositioning"] if "qtpositioning" in subarchives else []
    args = ("all_os", "android", "6.12.1", "android_x86", Settings.baseurl)
    if unknown is None:
        archives = QtArchives(*args, subarchives=subarchives, modules=modules)
        assert {package.name for package in archives.get_packages()} == set(subarchives)
    else:
        with pytest.raises(CliInputError) as error:
            QtArchives(*args, subarchives=subarchives, modules=modules)
        assert f"Qt 6.12.1 for all_os android android_x86 has no archive named {unknown}." in str(error.value)
        assert "Its archives are: qtbase, " in str(error.value) and "qtsvg" in str(error.value)


@pytest.mark.parametrize("modules, all_extra", [(["all"], True), (["qtwebengine"], False)])
def test_a_server_that_fails_does_not_pass_for_a_missing_extension(monkeypatch, modules, all_extra):
    def fail_for_extensions(path, *args, **kwargs):
        if "/extensions/" in path:
            raise ChecksumDownloadFailure(f"{path}\nServer response code: 503")
        return "a checksum"

    def get(url, *args, **kwargs):
        if "/extensions/" in url:
            raise ArchiveConnectionError(f"{url}\nServer response code: 503")
        return "<Updates/>"

    monkeypatch.setattr("aqt.archives.get_hash", fail_for_extensions)
    monkeypatch.setattr("aqt.archives.getUrl", get)
    monkeypatch.setattr("aqt.metadata.getUrl", get)
    with pytest.raises((ArchiveConnectionError, ChecksumDownloadFailure), match="503"):
        QtArchives("linux", "desktop", "6.8.3", "linux_gcc_64", Settings.baseurl, modules=modules, all_extra=all_extra)


def test_a_server_that_fails_does_not_pass_for_a_missing_qt(monkeypatch):
    def fail(path, *args, **kwargs):
        raise ChecksumDownloadFailure(f"https://download.qt.io/{path}\nServer response code: 503")

    monkeypatch.setattr("aqt.archives.get_hash", fail)
    with pytest.raises(ChecksumDownloadFailure, match="Server response code: 503"):
        QtArchives("linux", "desktop", "6.8.3", "linux_gcc_64", Settings.baseurl)
