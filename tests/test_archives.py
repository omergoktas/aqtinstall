import hashlib
import json
import os
import re
from itertools import groupby
from pathlib import Path
from typing import Dict, Iterable, List, Set

import pytest

from aqt.archives import (
    ModuleToPackage,
    QtArchives,
    QtPackage,
    Updates,
)
from aqt.exceptions import (
    ArchiveDownloadError,
    ArchiveListError,
    ChecksumDownloadFailure,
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


def test_qtarchive_parse_corrupt_xmlfile(monkeypatch, corrupt_xmlfile):
    monkeypatch.setattr("aqt.archives.getUrl", lambda *args, **kwargs: corrupt_xmlfile)
    monkeypatch.setattr(
        "aqt.archives.get_hash", lambda *args, **kwargs: hashlib.sha256(bytes(corrupt_xmlfile, "utf-8")).hexdigest()
    )

    with pytest.raises(ArchiveListError) as error:
        QtArchives("mac", "desktop", "1.2.3", "clang", Settings.baseurl)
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

    assert len(unvisited_modules) == 0, f"Failed to produce packages for {unvisited_modules}"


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


@pytest.mark.parametrize(
    "subarchives, modules, is_include_base, expect_archives",
    (
        (["qtbase"], [], True, {"qtbase-mingw.7z"}),
        # --archives should apply to debug_info and base, but not qtcharts module
        (
            ["qtbase"],
            ["all"],
            True,
            {"qtbase-mingw.7z", "qtbase-debug_info.7z", "weird-qtcharts.7z"},
        ),
        # don't allow archives from debug_info
        (
            ["qtbase"],
            ["qtcharts"],
            True,
            {"qtbase-mingw.7z", "weird-qtcharts.7z"},
        ),
        # don't include anything from base module
        (["qtbase"], [], False, set()),
        # --archives should apply to debug_info
        (
            ["qtbase"],
            ["all"],
            False,
            {"qtbase-debug_info.7z", "weird-qtcharts.7z"},
        ),
        # don't allow archives from debug_info
        (["qtbase"], ["qtcharts"], False, {"weird-qtcharts.7z"}),
    ),
)
def test_archives_weird_module_7z_name(
    monkeypatch,
    subarchives: List[str],
    modules: List[str],
    is_include_base: bool,
    expect_archives: Set[str],
):
    monkeypatch.setattr("aqt.archives.getUrl", lambda *args: qt_5140_xml_weird_module)
    monkeypatch.setattr(
        "aqt.archives.get_hash",
        lambda *args, **kwargs: hashlib.sha256(bytes(qt_5140_xml_weird_module, "utf-8")).hexdigest(),
    )

    qt_archives = make_qt_archives(subarchives, modules, is_include_base)
    archives = {pkg.archive for pkg in qt_archives.archives}
    assert archives == expect_archives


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
                    assert entry.release_date == expect["ReleaseDate"]
                    assert entry.description == expect["Description"]
                    count = 0
                    for item in entry.downloadable_archives:
                        count += 1
                        assert item in expect["DownloadableArchives"]
                    assert count == len(expect["DownloadableArchives"])
                    count = 0
                    for item in entry.auto_dependon:
                        count += 1
                        assert item in expect["AutoDependOn"]
                    assert count == len(expect["AutoDependOn"])
                    for item in entry.dependencies:
                        assert item in [expect["Dependencies"]]


@pytest.mark.parametrize(
    "target,in_file,expect_depend",
    [
        ("qt.qt5.5140.qtcharts.win32_mingw73", "windows-5140-update.xml", "qt.tools.win32_mingw730"),
    ],
)
def test_get_module_to_package(target: str, in_file: str, expect_depend: str):
    xml = (Path(__file__).parent / "data" / in_file).read_text("utf-8")
    base = ""
    update_xml = Updates.fromstring(base, xml)
    module = target.split(".")[-2]
    #
    packages = update_xml.get_depends(target)
    module_to_package = ModuleToPackage({module: packages})
    assert module_to_package.has_package(target)
    assert module_to_package.has_package(expect_depend)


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
        assert package.archive_path == (
            f"online/qtsdkrepository/windows_x86/extensions/{ext}/6120/{version}/msvc2022_64/"
            f"{package_name}/6.12.0-123test.7z"
        )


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
    from aqt.exceptions import ArchiveDownloadError
    from aqt.metadata import MetadataFactory

    def fetch_versions(*args):
        assert not qualified, "Explicit versions do not require directory discovery"
        if missing == "index":
            raise ArchiveDownloadError("Missing directory listing")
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
    raise ChecksumDownloadFailure("Failed to download checksum")


def _no_file(url, *args, **kwargs):
    raise ArchiveDownloadError(f"Failed to retrieve file at {url}\nServer response code: 404, reason: Not Found")


@pytest.fixture()
def windows_5140_xml():
    return (Path(__file__).parent / "data" / "windows-5140-update.xml").read_text("utf-8")


@pytest.fixture()
def allow_missing_hash():
    Settings.set_allow_missing_hash_for_session(True)
    yield
    Settings.set_allow_missing_hash_for_session(False)


def test_update_xml_without_checksum_is_an_error(monkeypatch, windows_5140_xml):
    monkeypatch.setattr("aqt.archives.getUrl", lambda *args, **kwargs: windows_5140_xml)
    monkeypatch.setattr("aqt.archives.get_hash", _no_checksum)

    with pytest.raises(MissingChecksumError) as error:
        QtArchives("windows", "desktop", "5.14.0", "win64_mingw73", Settings.baseurl)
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
