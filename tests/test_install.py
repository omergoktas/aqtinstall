import errno
import hashlib
import json
import logging
import os
import pickle
import posixpath
import re
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import textwrap
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from pkgutil import resolve_name
from tempfile import TemporaryDirectory
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import py7zr
import pytest

import aqt
from aqt.archives import QtPackage
from aqt.exceptions import (
    ArchiveExtractionError,
    CliInputError,
    DiskAccessNotPermitted,
    FileInUseError,
    FileNotOnServer,
    OutOfDiskSpace,
)
from aqt.helper import Settings
from aqt.installer import SEVENZIP_SIGNATURE, Cli, installer, run_installer
from aqt.lock import holds, only_run_in
from aqt.records import clear_unfinished, installed_qt, lock_of, uninstall_docs, uninstall_qt


class MockMultiprocessingManager:
    def dict(self):
        return {}

    def Condition(self):
        return threading.Condition()

    class Queue:
        def __init__(self, *args):
            pass

        def put_nowait(self, log_record: Optional[logging.LogRecord]):
            # NOTE: This is certainly not the right way to do this, but it works locally
            if not log_record or log_record.levelno < logging.INFO:
                return
            print(log_record.message, file=sys.stderr)

        def get(self, *args):
            return None


class MockWorkers:
    """
    By default, monkeypatch will only patch objects in the main process.
    When multiprocessing is used, child processes will not be patched.
    This class forces all work to be done in the main process, so that all
    patched objects remain patched.

    NOTE: This probably isn't the right way to solve the problem, but it is
    the only way I have found to solve it.
    """

    def __enter__(self):
        self.manager = MockMultiprocessingManager()
        return self

    def __exit__(self, *args):
        pass

    def run(self, work: Callable, tasks: List[Tuple], count: int):
        for arguments in tasks:
            work(*arguments)


GET_URL_TYPE = Callable[[str, Any], str]
DOWNLOAD_ARCHIVE_TYPE = Callable[[str, str, str, bytes, Any], None]
LIST_OF_FILES_AND_CONTENTS = Iterable[Dict[str, str]]


@dataclass
class PatchedFile:
    filename: str
    unpatched_content: str
    patched_content: Optional[str] = None  # When None, the file is expected not to be patched.

    def expected_content(self, **kwargs) -> str:
        if not self.patched_content:
            return self.unpatched_content
        return self.patched_content.format(**kwargs)


@dataclass
class MockArchive:
    filename_7z: str
    update_xml_name: str
    contents: Iterable[PatchedFile]
    version: str = ""
    arch_dir: str = ""
    should_install: bool = True
    extract_target: Optional[str] = None
    date: datetime = datetime.now()

    def xml_package_update(self) -> str:
        if self.extract_target:
            return textwrap.dedent(f"""\
                 <PackageUpdate>
                  <Name>{self.update_xml_name}</Name>
                  <Version>{self.version}-0-{self.date.strftime("%Y%m%d%H%M")}</Version>
                  <Description>none</Description>
                  <DownloadableArchives>{self.filename_7z}</DownloadableArchives>
                  <Operations>
                   <Operation name="Extract">
                    <Argument>{self.extract_target}</Argument>
                    <Argument>{self.filename_7z}</Argument>
                   </Operation>
                  </Operations>
                 </PackageUpdate>""")
        else:
            return textwrap.dedent(f"""\
                 <PackageUpdate>
                  <Name>{self.update_xml_name}</Name>
                  <Version>{self.version}-0-{self.date.strftime("%Y%m%d%H%M")}</Version>
                  <Description>none</Description>
                  <DownloadableArchives>{self.filename_7z}</DownloadableArchives>
                 </PackageUpdate>""")

    def write_compressed_archive(self, dest: Path) -> None:

        @contextmanager
        def pushd(path):
            old = os.getcwd()
            os.chdir(path)
            try:
                yield
            finally:
                os.chdir(old)

        def open_writable_archive():
            if self.filename_7z.endswith(".7z"):
                return py7zr.SevenZipFile(dest / self.filename_7z, "w")
            elif self.filename_7z.endswith(".tar.xz"):
                return tarfile.open(dest / self.filename_7z, "w:xz")
            # elif self.filename_7z.endswith(".zip"):
            #     return tarfile.open(dest / "DUMMY-NOT-USED", "w")
            else:
                assert False, "Archive type not supported"

        def write_to_archive(arc, src, arcname):
            if self.filename_7z.endswith(".7z"):
                arc.writeall(path=src, arcname=arcname)
            elif self.filename_7z.endswith(".tar.xz"):
                arc.add(name=src, arcname=arcname)
            # elif self.filename_7z.endswith(".zip"):
            #     shutil.make_archive(str(dest / self.filename_7z), "zip", src)

        with TemporaryDirectory() as temp_dir, open_writable_archive() as archive:
            # if the Updates.xml file uses Operations/Operation[@name='Extract'] elements then the names
            # of archive members do not include the version and arch_dir path segments, instead they are
            # supplied by an Argument element which is used when the archive is extracted.
            temp_path = Path(temp_dir)
            arch_dir = self.arch_dir if not self.extract_target else ""

            # Create directories first
            for folder in ("bin", "lib", "mkspecs"):
                (temp_path / arch_dir / folder).mkdir(parents=True, exist_ok=True)

            # Write all content files and make executable if in bin/
            for patched_file in self.contents:
                full_path = temp_path / arch_dir / patched_file.filename
                if not full_path.parent.exists():
                    full_path.parent.mkdir(parents=True)
                full_path.write_text(patched_file.unpatched_content, "utf_8")
                if "bin/" in patched_file.filename:
                    # Make all files in bin executable
                    full_path.chmod(full_path.stat().st_mode | 0o111)

            if self.extract_target:
                # mimic Qt extension archive with multiple top level relative directories.
                with pushd(temp_path):
                    write_to_archive(archive, ".", None)
            else:
                archive_name = "5.9" if self.version == "5.9.0" else self.version
                write_to_archive(archive, temp_path, arcname=archive_name)


def make_mock_geturl_download_archive(
    *,
    standard_archives: List[MockArchive],
    desktop_archives: Optional[List[MockArchive]] = None,
    extpdf_archives: Optional[List[MockArchive]] = None,
    extweb_archives: Optional[List[MockArchive]] = None,
    standard_updates_url: str,
    desktop_updates_url: str = "",
    extpdf_updates_url: str = "",
    extweb_updates_url: str = "",
) -> Tuple[GET_URL_TYPE, DOWNLOAD_ARCHIVE_TYPE]:
    """
    Returns a mock 'getUrl' and a mock 'downloadArchive' function.
    """
    if desktop_archives is None:
        desktop_archives = []
    if extpdf_archives is None:
        extpdf_archives = []
    if extweb_archives is None:
        extweb_archives = []
    for _archive in [*standard_archives, *desktop_archives, *extpdf_archives, *extweb_archives]:
        assert re.match(r".*\.(7z|tar\.xz)$", _archive.filename_7z), "Unsupported file type"

    def _generate_package_update_xml(archive: MockArchive) -> str:
        """Helper to generate package XML with proper addon structure for Qt 6.8"""
        is_qt68_addon = (
            archive.version.startswith("6.8")
            and "addons" in archive.update_xml_name
            and not archive.update_xml_name.endswith(("_64", "_arm64", "_32", "wasm_singlethread"))
        )

        return textwrap.dedent(f"""\
            <PackageUpdate>
             <Name>{archive.update_xml_name}</Name>
             <Version>{archive.version}-0-{archive.date.strftime("%Y%m%d%H%M")}</Version>
             <Description>{getattr(archive, "package_desc", "none")}</Description>
             <DownloadableArchives>{archive.filename_7z}</DownloadableArchives>
             {"<Dependencies>qt.qt6.680.gcc_64</Dependencies>" if is_qt68_addon else ""}
            </PackageUpdate>""")

    standard_xml = "<Updates>\n{}\n</Updates>".format(
        "\n".join([_generate_package_update_xml(archive) for archive in standard_archives])
    )
    desktop_xml = "<Updates>\n{}\n</Updates>".format(
        "\n".join([_generate_package_update_xml(archive) for archive in desktop_archives])
    )
    extpdf_xml = "<Updates>\n{}\n</Updates>".format("\n".join([archive.xml_package_update() for archive in extpdf_archives]))
    extweb_xml = "<Updates>\n{}\n</Updates>".format("\n".join([archive.xml_package_update() for archive in extweb_archives]))
    merged_xml = "<Updates>\n{}{}\n</Updates>".format(
        "\n".join([_generate_package_update_xml(archive) for archive in standard_archives]),
        "\n".join([_generate_package_update_xml(archive) for archive in desktop_archives]),
    )

    # Empty extension XML response
    empty_extension_xml = "<Updates></Updates>"

    # Extension URLs and their corresponding XMLs for Qt {}+
    qt68_extensions = {
        # Desktop extensions
        "/extensions/qtwebengine/680/x86_64/": empty_extension_xml,
        "/extensions/qtpdf/680/x86_64/": empty_extension_xml,
        # WASM extensions
        "/extensions/qtwebengine/680/wasm_singlethread/": empty_extension_xml,
        "/extensions/qtpdf/680/wasm_singlethread/": empty_extension_xml,
    }

    def mock_getUrl(url: str, *args, **kwargs) -> str:
        # Handle main Updates.xml files
        if standard_updates_url == desktop_updates_url and url.endswith(standard_updates_url):
            return merged_xml
        for xml, updates_url in (
            (standard_xml, standard_updates_url),
            (desktop_xml, desktop_updates_url),
            (extpdf_xml, extpdf_updates_url),
            (extweb_xml, extweb_updates_url),
        ):
            basename = posixpath.dirname(updates_url)
            if not updates_url:
                continue
            elif url.endswith(updates_url):
                return xml
            elif basename in url and url.endswith(".sha256"):
                filename = url.split("/")[-1][: -len(".sha256")]
                return f"{hashlib.sha256(bytes(xml, 'utf-8')).hexdigest()} {filename}"

        # Handle extension URLs
        for ext_path, ext_xml in qt68_extensions.items():
            if ext_path in url:
                if url.endswith(".sha256"):
                    return f"{hashlib.sha256(bytes(ext_xml, 'utf-8')).hexdigest()} Updates.xml"
                elif url.endswith("Updates.xml"):
                    return ext_xml

        """
        extensions urls may or may not exist.
        """
        if "/extensions/" in url:
            raise FileNotOnServer(f"Failed to retrieve file at {url}\nServer response code: 404, reason: Not Found")

        assert False, f"No mocked url available for '{url}'"

    def mock_download_archive(url: str, out: str, *args):
        """Make a mocked 7z archive at out_filename"""

        def locate_archive() -> MockArchive:
            for archive in [*standard_archives, *desktop_archives, *extpdf_archives, *extweb_archives]:
                if Path(out).name == archive.filename_7z:
                    return archive
            assert False, "Requested an archive that was not mocked"

        locate_archive().write_compressed_archive(Path(out).parent)

    return mock_getUrl, mock_download_archive


@pytest.fixture(autouse=True)
def disable_multiprocessing(monkeypatch):
    # This blocks all multiprocessing, which would otherwise spawn processes that are not monkeypatched
    monkeypatch.setattr("aqt.installer.Workers", MockWorkers)


def qtcharts_module(ver: str, arch: str) -> MockArchive:
    addons = "addons." if ver[0] == "6" else ""
    prefix = "qt" if ver.startswith("5.9.") else f"qt.qt{ver[0]}"
    os_name = {
        "linux_gcc_64": "linux",
        "gcc_64": "linux",
        "linux_gcc_arm64": "linux",
        "wasm_singlethread": "windows",  # Keep windows for wasm
        "wasm_multithread": "windows",
    }.get(arch, "windows")

    return MockArchive(
        filename_7z=f"qtcharts-{os_name}-{arch}.7z",  # Use os_name lookup
        update_xml_name=f"{prefix}.{ver.replace('.', '')}.{addons}qtcharts.{arch}",
        version=ver,
        contents=(
            PatchedFile(
                filename="modules/Charts.json",
                unpatched_content=textwrap.dedent(f"""\
                    {{
                        "module_name": "Charts",
                        "version": "{ver}",
                        "built_with": {{
                            "compiler_id": "GNU",
                            "compiler_target": "",
                            "compiler_version": "1.2.3.4",
                            "cross_compiled": false,
                            "target_system": "{os_name.title()}"
                        }}
                    }}
                    """),
                patched_content=None,  # it doesn't get patched
            ),
        ),
    )


def qtpositioning_module(ver: str, arch: str) -> MockArchive:
    addons = "addons." if ver[0] == "6" else ""
    prefix = "qt" if ver.startswith("5.9.") else f"qt.qt{ver[0]}"
    os_name = {
        "linux_gcc_64": "linux",
        "gcc_64": "linux",
        "linux_gcc_arm64": "linux",
        "wasm_singlethread": "windows",  # Keep windows for wasm
        "wasm_multithread": "windows",
    }.get(arch, "windows")
    return MockArchive(
        filename_7z=f"qtlocation-{os_name}-{arch}.7z",  # Use os_name lookup
        update_xml_name=f"{prefix}.{ver.replace('.', '')}.{addons}qtpositioning.{arch}",
        version=ver,
        contents=(
            PatchedFile(
                filename="modules/Positioning.json",
                unpatched_content=textwrap.dedent(f"""\
                    {{
                        "module_name": "Positioning",
                        "version": "{ver}",
                        "built_with": {{
                            "compiler_id": "GNU",
                            "compiler_target": "",
                            "compiler_version": "1.2.3.4",
                            "cross_compiled": false,
                            "target_system": "{os_name.title()}"
                        }}
                    }}
                    """),
                patched_content=None,  # it doesn't get patched
            ),
        ),
    )


def plain_qtbase_archive(update_xml_name: str, arch: str, host: str = "windows", should_install: bool = True) -> MockArchive:
    return MockArchive(
        filename_7z=f"qtbase-{host}-{arch}.7z",
        update_xml_name=update_xml_name,
        contents=(
            PatchedFile(
                filename="mkspecs/qconfig.pri",
                unpatched_content="... blah blah blah ...\n"
                "QT_EDITION = Not OpenSource\n"
                "QT_LICHECK = Not Empty\n"
                "... blah blah blah ...\n",
                patched_content="... blah blah blah ...\nQT_EDITION = OpenSource\nQT_LICHECK =\n... blah blah blah ...\n",
            ),
        ),
        should_install=should_install,
    )


def plain_qt6base_archive(
    update_xml_name: str, arch: str, host: str = "windows", should_install: bool = True
) -> MockArchive:
    return MockArchive(
        filename_7z=f"qtbase-{host}-{arch}.7z",
        update_xml_name=update_xml_name,
        contents=(),
        should_install=should_install,
    )


def tool_archive(host: str, tool_name: str, variant: str, date: datetime = datetime.now()) -> MockArchive:
    return MockArchive(
        filename_7z=f"{tool_name}-{host}-{variant}.7z",
        update_xml_name=variant,
        contents=(
            PatchedFile(
                filename=f"bin/{tool_name}-{variant}.exe",
                unpatched_content="Some executable binary file",
                patched_content=None,  # it doesn't get patched
            ),
        ),
        should_install=True,
        date=date,
    )


@pytest.mark.parametrize(
    "cmd, host, target, version, arch, arch_dir, updates_url, archives, expect_out",
    (
        (
            "install-tool linux desktop tools_qtcreator qt.tools.qtcreator".split(),
            "linux",
            "desktop",
            "1.2.3-0-197001020304",
            {"std": ""},
            {"std": ""},
            {"std": "linux_x64/desktop/tools_qtcreator/Updates.xml"},
            {"std": [tool_archive("linux", "tools_qtcreator", "qt.tools.qtcreator")]},
            re.compile(
                r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"INFO    : Downloading qt.tools.qtcreator...\n"
                r"Finished installation of tools_qtcreator-linux-qt.tools.qtcreator.7z in .*\n"
                r"INFO    : Finished installation\n"
                r"INFO    : Time elapsed: .* second"
            ),
        ),
        (
            "install-tool linux desktop sdktool qt.tools.qtcreator".split(),
            "linux",
            "desktop",
            "10.0.1-0-202305050734",
            {"std": ""},
            {"std": ""},
            {"std": "linux_x64/desktop/sdktool/Updates.xml"},
            {"std": [tool_archive("linux", "sdktool", "qt.tools.qtcreator")]},
            re.compile(
                r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"INFO    : Downloading qt.tools.qtcreator...\n"
                r"Finished installation of sdktool-linux-qt.tools.qtcreator.7z in .*\n"
                r"INFO    : Finished installation\n"
                r"INFO    : Time elapsed: .* second"
            ),
        ),
        (  # Mixing --modules with --archives
            "install-qt windows desktop 5.14.0 win32_mingw73 -m qtcharts --archives qtbase".split(),
            "windows",
            "desktop",
            "5.14.0",
            {"std": "win32_mingw73"},
            {"std": "mingw73_32"},
            {"std": "windows_x86/desktop/qt5_5140/Updates.xml"},
            {
                "std": [
                    plain_qtbase_archive("qt.qt5.5140.win32_mingw73", "win32_mingw73"),
                    MockArchive(
                        filename_7z="qtcharts-windows-win32_mingw73.7z",
                        update_xml_name="qt.qt5.5140.qtcharts.win32_mingw73",
                        contents=(PatchedFile(filename="lib/qtcharts.h", unpatched_content="... charts ...\n"),),
                        should_install=True,
                    ),
                    MockArchive(
                        filename_7z="qtlottie-windows-win32_mingw73.7z",
                        update_xml_name="qt.qt5.5140.qtlottie.win32_mingw73",
                        contents=(PatchedFile(filename="lib/qtlottie.h", unpatched_content="... lottie ...\n"),),
                        should_install=False,
                    ),
                ]
            },
            re.compile(
                r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"INFO    : Downloading qtbase...\n"
                r"Finished installation of qtbase-windows-win32_mingw73.7z in .*\n"
                r"INFO    : Downloading qtcharts...\n"
                r"Finished installation of qtcharts-windows-win32_mingw73.7z in .*\n"
                r"INFO    : Finished installation\n"
                r"INFO    : Time elapsed: .* second"
            ),
        ),
        (
            "install-src windows desktop 5.14.2".split(),
            "windows",
            "desktop",
            "5.14.2",
            {"std": ""},
            {"std": ""},
            {"std": "windows_x86/desktop/qt5_5142_src_doc_examples/Updates.xml"},
            {
                "std": [
                    MockArchive(
                        filename_7z="qtbase-everywhere-src-5.14.2.7z",
                        update_xml_name="qt.qt5.5142.src",
                        version="5.14.2",
                        contents=(
                            PatchedFile(
                                filename="Src/qtbase/QtBaseSource.cpp",
                                unpatched_content="int main(){ return 0; }",
                                patched_content=None,  # not patched
                            ),
                        ),
                    ),
                ]
            },
            re.compile(
                r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"WARNING : The parameter 'target' with value 'desktop' is deprecated "
                r"and marked for removal in a future version of aqt\.\n"
                r"In the future, please omit this parameter\.\n"
                r"INFO    : Downloading qtbase\.\.\.\n"
                r"Finished installation of qtbase-everywhere-src-5\.14\.2\.7z in .*\n"
                r"INFO    : Finished installation\n"
                r"INFO    : Time elapsed: .* second"
            ),
        ),
        (
            "install-src linux desktop 6.5.0".split(),
            "linux",
            "desktop",
            "6.5.0",
            {"std": ""},
            {"std": ""},
            {"std": "linux_x64/desktop/qt6_650_src_doc_examples/Updates.xml"},
            {
                "std": [
                    MockArchive(
                        filename_7z="qtbase-everywhere-src-6.5.0.tar.xz",
                        update_xml_name="qt.qt6.650.src",
                        version="6.5.0",
                        contents=(
                            PatchedFile(
                                filename="Src/qtbase/QtBaseSource.cpp",
                                unpatched_content="int main(){ return 0; }",
                                patched_content=None,  # not patched
                            ),
                        ),
                    ),
                ]
            },
            re.compile(
                r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"WARNING : The parameter 'target' with value 'desktop' is deprecated "
                r"and marked for removal in a future version of aqt\.\n"
                r"In the future, please omit this parameter\.\n"
                r"INFO    : Downloading qtbase\.\.\.\n"
                r"([^\n]*Extracting may be unsafe; consider updating Python to 3.11.4 or greater\n)?"
                r"Finished installation of qtbase-everywhere-src-6\.5\.0\.tar\.xz in .*\n"
                r"INFO    : Finished installation\n"
                r"INFO    : Time elapsed: .* second"
            ),
        ),
        (
            "install-src windows 5.14.2".split(),
            "windows",
            "desktop",
            "5.14.2",
            {"std": ""},
            {"std": ""},
            {"std": "windows_x86/desktop/qt5_5142_src_doc_examples/Updates.xml"},
            {
                "std": [
                    MockArchive(
                        filename_7z="qtbase-everywhere-src-5.14.2.7z",
                        update_xml_name="qt.qt5.5142.src",
                        version="5.14.2",
                        contents=(
                            PatchedFile(
                                filename="Src/qtbase/QtBaseSource.cpp",
                                unpatched_content="int main(){ return 0; }",
                                patched_content=None,  # not patched
                            ),
                        ),
                    )
                ]
            },
            re.compile(
                r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"INFO    : Downloading qtbase\.\.\.\n"
                r"Finished installation of qtbase-everywhere-src-5\.14\.2\.7z in .*\n"
                r"INFO    : Finished installation\n"
                r"INFO    : Time elapsed: .* second"
            ),
        ),
        (
            "install-qt windows desktop 5.9.0 win32_mingw53".split(),
            "windows",
            "desktop",
            "5.9.0",
            {"std": "win32_mingw53"},
            {"std": "mingw53_32"},
            {"std": "windows_x86/desktop/qt5_59/Updates.xml"},
            {"std": [plain_qtbase_archive("qt.59.win32_mingw53", "win32_mingw53")]},
            re.compile(
                r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"INFO    : Downloading qtbase...\n"
                r"Finished installation of qtbase-windows-win32_mingw53.7z in .*\n"
                r"INFO    : Finished installation\n"
                r"INFO    : Time elapsed: .* second"
            ),
        ),
        (
            "install-qt windows desktop 5.14.0 win32_mingw73".split(),
            "windows",
            "desktop",
            "5.14.0",
            {"std": "win32_mingw73"},
            {"std": "mingw73_32"},
            {"std": "windows_x86/desktop/qt5_5140/Updates.xml"},
            {"std": [plain_qtbase_archive("qt.qt5.5140.win32_mingw73", "win32_mingw73")]},
            re.compile(
                r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"INFO    : Downloading qtbase...\n"
                r"Finished installation of qtbase-windows-win32_mingw73.7z in .*\n"
                r"INFO    : Finished installation\n"
                r"INFO    : Time elapsed: .* second"
            ),
        ),
        (
            "install-qt windows desktop 5.14.0 win64_mingw73 -m qtcharts".split(),
            "windows",
            "desktop",
            "5.14.0",
            {"std": "win64_mingw73"},
            {"std": "mingw73_64"},
            {"std": "windows_x86/desktop/qt5_5140/Updates.xml"},
            {
                "std": [
                    plain_qtbase_archive("qt.qt5.5140.win64_mingw73", "win64_mingw73"),
                    qtcharts_module("5.14.0", "win64_mingw73"),
                ]
            },
            re.compile(
                r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"INFO    : Downloading qtbase...\n"
                r"Finished installation of qtbase-windows-win64_mingw73.7z in .*\n"
                r"INFO    : Downloading qtcharts...\n"
                r"Finished installation of qtcharts-windows-win64_mingw73.7z in .*\n"
                r"INFO    : Finished installation\n"
                r"INFO    : Time elapsed: .* second"
            ),
        ),
        (
            "install-qt windows desktop 6.2.0 win64_mingw73 -m qtpositioning --noarchives".split(),
            "windows",
            "desktop",
            "6.2.0",
            {"std": "win64_mingw73"},
            {"std": "mingw73_64"},
            {"std": "windows_x86/desktop/qt6_620/Updates.xml"},
            {
                "std": [
                    plain_qt6base_archive("qt.qt6.620.win64_mingw73", "win64_mingw73", should_install=False),
                    qtpositioning_module("6.2.0", "win64_mingw73"),
                ]
            },
            re.compile(
                r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"INFO    : Downloading qtlocation...\n"
                r"Finished installation of qtlocation-windows-win64_mingw73.7z in .*\n"
                r"INFO    : Finished installation\n"
                r"INFO    : Time elapsed: .* second"
            ),
        ),
        (
            "install-qt windows desktop 6.1.0 win64_mingw81 -m qtcharts".split(),
            "windows",
            "desktop",
            "6.1.0",
            {"std": "win64_mingw81"},
            {"std": "mingw81_64"},
            {"std": "windows_x86/desktop/qt6_610/Updates.xml"},
            {
                "std": [
                    plain_qt6base_archive("qt.qt6.610.win64_mingw81", "win64_mingw81"),
                    qtcharts_module("6.1.0", "win64_mingw81"),
                ]
            },
            re.compile(
                r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"INFO    : Downloading qtbase...\n"
                r"Finished installation of qtbase-windows-win64_mingw81.7z in .*\n"
                r"INFO    : Downloading qtcharts...\n"
                r"Finished installation of qtcharts-windows-win64_mingw81.7z in .*\n"
                r"INFO    : Finished installation\n"
                r"INFO    : Time elapsed: .* second"
            ),
        ),
        (  # Duplicates in the modules list
            "install-qt windows desktop 6.1.0 win64_mingw81 -m qtcharts qtcharts qtcharts".split(),
            "windows",
            "desktop",
            "6.1.0",
            {"std": "win64_mingw81"},
            {"std": "mingw81_64"},
            {"std": "windows_x86/desktop/qt6_610/Updates.xml"},
            {
                "std": [
                    plain_qt6base_archive("qt.qt6.610.win64_mingw81", "win64_mingw81"),
                    qtcharts_module("6.1.0", "win64_mingw81"),
                ]
            },
            re.compile(
                r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"INFO    : Downloading qtbase...\n"
                r"Finished installation of qtbase-windows-win64_mingw81.7z in .*\n"
                r"INFO    : Downloading qtcharts...\n"
                r"Finished installation of qtcharts-windows-win64_mingw81.7z in .*\n"
                r"INFO    : Finished installation\n"
                r"INFO    : Time elapsed: .* second"
            ),
        ),
        (
            "install-qt windows android 6.1.0 android_armv7".split(),
            "windows",
            "android",
            "6.1.0",
            {"std": "android_armv7"},
            {"std": "android_armv7"},
            {"std": "windows_x86/android/qt6_610_armv7/Updates.xml"},
            {
                "std": [
                    MockArchive(
                        filename_7z="qtbase-windows-android_armv7.7z",
                        update_xml_name="qt.qt6.610.android_armv7",
                        contents=(
                            # Qt 6 non-desktop should patch qmake script and target_qt.conf
                            PatchedFile(
                                filename="bin/target_qt.conf",
                                unpatched_content="Prefix=/Users/qt/work/install/target\n"
                                "HostPrefix=../../\n"
                                "HostData=target\n",
                                patched_content="Prefix={base_dir}{sep}6.1.0{sep}android_armv7{sep}target\n"
                                "HostPrefix=../../mingw1234_64\n"
                                "HostData=../android_armv7\n",
                            ),
                            PatchedFile(
                                filename="bin/qmake.bat",
                                unpatched_content="... blah blah blah ...\n"
                                "/Users/qt/work/install/bin\n"
                                "... blah blah blah ...\n",
                                patched_content="... blah blah blah ...\n"
                                "{base_dir}\\6.1.0\\mingw1234_64\\bin\n"
                                "... blah blah blah ...\n",
                            ),
                        ),
                    ),
                ]
            },
            re.compile(
                r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"WARNING : You are installing the android version of Qt, which requires that the desktop version of "
                r"Qt is also installed. You can install it with the following command:\n"
                r"          `aqt install-qt windows desktop 6.1.0 win64_mingw1234`\n"
                r"INFO    : Downloading qtbase...\n"
                r"Finished installation of qtbase-windows-android_armv7.7z in .*\n"
                r"INFO    : Patching .*6\.1\.0[/\\]android_armv7[/\\]bin[/\\]qmake.bat\n"
                r"INFO    : Patching .*6\.1\.0[/\\]android_armv7[/\\]bin[/\\]target_qt.conf\n"
                r"INFO    : Finished installation\n"
                r"INFO    : Time elapsed: .* second"
            ),
        ),
        (
            # --host-folder names the desktop Qt, so no MinGW build is looked for or guessed
            "install-qt windows android 6.1.0 android_armv7 --host-folder msvc2019_64".split(),
            "windows",
            "android",
            "6.1.0",
            {"std": "android_armv7"},
            {"std": "android_armv7"},
            {"std": "windows_x86/android/qt6_610_armv7/Updates.xml"},
            {
                "std": [
                    MockArchive(
                        filename_7z="qtbase-windows-android_armv7.7z",
                        update_xml_name="qt.qt6.610.android_armv7",
                        contents=(
                            PatchedFile(
                                filename="bin/target_qt.conf",
                                unpatched_content="Prefix=/Users/qt/work/install/target\n"
                                "HostPrefix=../../\n"
                                "HostData=target\n",
                                patched_content="Prefix={base_dir}{sep}6.1.0{sep}android_armv7{sep}target\n"
                                "HostPrefix=../../msvc2019_64\n"
                                "HostData=../android_armv7\n",
                            ),
                            PatchedFile(
                                filename="bin/qmake.bat",
                                unpatched_content="... blah blah blah ...\n"
                                "/Users/qt/work/install/bin\n"
                                "... blah blah blah ...\n",
                                patched_content="... blah blah blah ...\n"
                                "{base_dir}\\6.1.0\\msvc2019_64\\bin\n"
                                "... blah blah blah ...\n",
                            ),
                        ),
                    ),
                ]
            },
            re.compile(
                r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"WARNING : The desktop Qt that `--host-folder` names is not installed at .*msvc2019_64; "
                r"install it before using this Qt\.\n"
                r"INFO    : Downloading qtbase...\n"
                r"Finished installation of qtbase-windows-android_armv7.7z in .*\n"
                r"INFO    : Patching .*6\.1\.0[/\\]android_armv7[/\\]bin[/\\]qmake.bat\n"
                r"INFO    : Patching .*6\.1\.0[/\\]android_armv7[/\\]bin[/\\]target_qt.conf\n"
                r"INFO    : Finished installation\n"
                r"INFO    : Time elapsed: .* second"
            ),
        ),
        # --autodesktop test edited
        (
            "install-qt windows desktop 6.5.2 win64_msvc2019_arm64 --autodesktop".split(),
            "windows",
            "desktop",
            "6.5.2",
            {"std": "win64_msvc2019_arm64", "desk": "win64_msvc2019_64"},
            {"std": "msvc2019_arm64", "desk": "msvc2019_64"},
            {
                "std": "windows_x86/desktop/qt6_652/Updates.xml",
                "desk": "windows_x86/desktop/qt6_652/Updates.xml",
            },
            {
                "std": [
                    MockArchive(
                        filename_7z="qtbase-windows-win64_msvc2019_arm64.7z",
                        update_xml_name="qt.qt6.652.win64_msvc2019_arm64",
                        contents=(
                            # Qt 6 msvc-arm64 should patch qmake script and target_qt.conf
                            PatchedFile(
                                filename="bin/target_qt.conf",
                                unpatched_content="Prefix=/Users/qt/work/install/target\n"
                                "HostPrefix=../../\n"
                                "HostData=target\n",
                                patched_content="Prefix={base_dir}{sep}6.5.2{sep}msvc2019_arm64{sep}target\n"
                                "HostPrefix=../../msvc2019_64\n"
                                "HostData=../msvc2019_arm64\n",
                            ),
                            PatchedFile(
                                filename="bin/qmake.bat",
                                unpatched_content="... blah blah blah ...\n"
                                "/Users/qt/work/install/bin\n"
                                "... blah blah blah ...\n",
                                patched_content="... blah blah blah ...\n"
                                "{base_dir}\\6.5.2\\msvc2019_64\\bin\n"
                                "... blah blah blah ...\n",
                            ),
                            PatchedFile(
                                filename="bin/qtpaths.bat",
                                unpatched_content="... blah blah blah ...\n"
                                "/Users/qt/work/install/bin\n"
                                "... blah blah blah ...\n",
                                patched_content="... blah blah blah ...\n"
                                "{base_dir}\\6.5.2\\msvc2019_64\\bin\n"
                                "... blah blah blah ...\n",
                            ),
                            PatchedFile(
                                filename="bin/qmake6.bat",
                                unpatched_content="... blah blah blah ...\n"
                                "/Users/qt/work/install/bin\n"
                                "... blah blah blah ...\n",
                                patched_content="... blah blah blah ...\n"
                                "{base_dir}\\6.5.2\\msvc2019_64\\bin\n"
                                "... blah blah blah ...\n",
                            ),
                            PatchedFile(
                                filename="bin/qtpaths6.bat",
                                unpatched_content="... blah blah blah ...\n"
                                "/Users/qt/work/install/bin\n"
                                "... blah blah blah ...\n",
                                patched_content="... blah blah blah ...\n"
                                "{base_dir}\\6.5.2\\msvc2019_64\\bin\n"
                                "... blah blah blah ...\n",
                            ),
                        ),
                    ),
                ],
                "desk": [plain_qt6base_archive("qt.qt6.652.win64_msvc2019_64", "win64_msvc2019_64", host="windows")],
            },
            re.compile(
                r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"INFO    : You are installing the MSVC Arm64 version of Qt\n"
                r"INFO    : Downloading qtbase...\n"
                r"(?:.*\n)*?"
                r"(INFO    : Patching .*?[/\\]6\.5\.2[/\\]msvc2019_arm64[/\\]bin[/\\](?:qmake|qtpaths)(?:6)?\.bat\n)*"
                r"INFO    : \n"
                r"INFO    : Autodesktop will now install windows desktop 6\.5\.2 "
                r"win64_msvc2019_64 as required by MSVC Arm64\n"
                r"INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"INFO    : Downloading qtbase...\n"
                r"(?:.*\n)*$"
            ),
        ),
        (
            "install-qt linux android 6.4.1 android_arm64_v8a".split(),
            "linux",
            "android",
            "6.4.1",
            {"std": "android_arm64_v8a"},
            {"std": "android_arm64_v8a"},
            {"std": "linux_x64/android/qt6_641_arm64_v8a/Updates.xml"},
            {
                "std": [
                    MockArchive(
                        filename_7z="qtbase-MacOS-MacOS_12-Clang-Android-Android_ANY-ARM64.7z",
                        update_xml_name="qt.qt6.641.android_arm64_v8a",
                        contents=(
                            # Qt 6 non-desktop should patch qmake script and target_qt.conf
                            PatchedFile(
                                filename="mkspecs/qdevice.pri",
                                unpatched_content="blah blah blah...\n"
                                "DEFAULT_ANDROID_NDK_HOST = mac-x86_64\n"
                                "blah blah blah...\n",
                                patched_content="blah blah blah...\n"
                                "DEFAULT_ANDROID_NDK_HOST = linux-x86_64\n"
                                "blah blah blah...\n",
                            ),
                            PatchedFile(
                                filename="bin/target_qt.conf",
                                unpatched_content="Prefix=/Users/qt/work/install/target\n"
                                "HostPrefix=../../\n"
                                "HostData=target\n"
                                "HostLibraryExecutables=./bin\n"
                                "HostLibraryExecutables=./libexec\n",
                                patched_content="Prefix={base_dir}{sep}6.4.1{sep}android_arm64_v8a{sep}target\n"
                                "HostPrefix=../../gcc_64\n"
                                "HostData=../android_arm64_v8a\n"
                                "HostLibraryExecutables=./libexec\n"
                                "HostLibraryExecutables=./libexec\n",
                            ),
                            PatchedFile(
                                filename="bin/qmake",
                                unpatched_content="... blah blah blah ...\n"
                                "/home/qt/work/install/bin\n"
                                "/Users/qt/work/install/bin\n"
                                "... blah blah blah ...\n",
                                patched_content="... blah blah blah ...\n"
                                "{base_dir}/6.4.1/gcc_64/bin\n"
                                "{base_dir}/6.4.1/gcc_64/bin\n"
                                "... blah blah blah ...\n",
                            ),
                            PatchedFile(
                                filename="bin/qtpaths",
                                unpatched_content="... blah blah blah ...\n"
                                "/home/qt/work/install/bin\n"
                                "/Users/qt/work/install/bin\n"
                                "... blah blah blah ...\n",
                                patched_content="... blah blah blah ...\n"
                                "{base_dir}/6.4.1/gcc_64/bin\n"
                                "{base_dir}/6.4.1/gcc_64/bin\n"
                                "... blah blah blah ...\n",
                            ),
                        ),
                    ),
                ]
            },
            re.compile(
                r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"WARNING : You are installing the android version of Qt, which requires that the desktop version of "
                r"Qt is also installed. You can install it with the following command:\n"
                r"          `aqt install-qt linux desktop 6\.4\.1 gcc_64`\n"
                r"INFO    : Downloading qtbase\.\.\.\n"
                r"Finished installation of qtbase-MacOS-MacOS_12-Clang-Android-Android_ANY-ARM64\.7z in .*\n"
                r"INFO    : Patching .*6\.4\.1[/\\]android_arm64_v8a[/\\]bin[/\\]qmake\n"
                r"INFO    : Patching .*6\.4\.1[/\\]android_arm64_v8a[/\\]bin[/\\]qtpaths\n"
                r"INFO    : Patching .*6\.4\.1[/\\]android_arm64_v8a[/\\]bin[/\\]target_qt.conf\n"
                r"INFO    : Finished installation\n"
                r"INFO    : Time elapsed: .* second"
            ),
        ),
        (
            "install-qt linux android 6.3.0 android_arm64_v8a".split(),
            "linux",
            "android",
            "6.3.0",
            {"std": "android_arm64_v8a"},
            {"std": "android_arm64_v8a"},
            {"std": "linux_x64/android/qt6_630_arm64_v8a/Updates.xml"},
            {
                "std": [
                    MockArchive(
                        filename_7z="qtbase-linux-android_arm64_v8a.7z",
                        update_xml_name="qt.qt6.630.android_arm64_v8a",
                        contents=(
                            # Qt 6 non-desktop should patch qmake script and target_qt.conf
                            PatchedFile(
                                filename="bin/target_qt.conf",
                                unpatched_content="Prefix=/home/qt/work/install/target\n"
                                "HostPrefix=../../\n"
                                "HostData=target\n",
                                patched_content="Prefix={base_dir}{sep}6.3.0{sep}android_arm64_v8a{sep}target\n"
                                "HostPrefix=../../gcc_64\n"
                                "HostData=../android_arm64_v8a\n",
                            ),
                            PatchedFile(
                                filename="bin/qmake",
                                unpatched_content="... blah blah blah ...\n"
                                "/home/qt/work/install/bin\n"
                                "... blah blah blah ...\n",
                                patched_content="... blah blah blah ...\n"
                                "{base_dir}/6.3.0/gcc_64/bin\n"
                                "... blah blah blah ...\n",
                            ),
                            PatchedFile(
                                filename="bin/qtpaths",
                                unpatched_content="... blah blah blah ...\n"
                                "/home/qt/work/install/bin\n"
                                "... blah blah blah ...\n",
                                patched_content="... blah blah blah ...\n"
                                "{base_dir}/6.3.0/gcc_64/bin\n"
                                "... blah blah blah ...\n",
                            ),
                        ),
                    ),
                ]
            },
            re.compile(
                r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"WARNING : You are installing the android version of Qt, which requires that the desktop version of "
                r"Qt is also installed. You can install it with the following command:\n"
                r"          `aqt install-qt linux desktop 6\.3\.0 gcc_64`\n"
                r"INFO    : Downloading qtbase...\n"
                r"Finished installation of qtbase-linux-android_arm64_v8a.7z in .*\n"
                r"INFO    : Patching .*6\.3\.0[/\\]android_arm64_v8a[/\\]bin[/\\]qmake\n"
                r"INFO    : Patching .*6\.3\.0[/\\]android_arm64_v8a[/\\]bin[/\\]qtpaths\n"
                r"INFO    : Patching .*6\.3\.0[/\\]android_arm64_v8a[/\\]bin[/\\]target_qt.conf\n"
                r"INFO    : Finished installation\n"
                r"INFO    : Time elapsed: .* second"
            ),
        ),
        (
            "install-qt mac ios 6.1.2".split(),
            "mac",
            "ios",
            "6.1.2",
            {"std": "ios"},
            {"std": "ios"},
            {"std": "mac_x64/ios/qt6_612/Updates.xml"},
            {
                "std": [
                    MockArchive(
                        filename_7z="qtbase-mac-ios.7z",
                        update_xml_name="qt.qt6.612.ios",
                        contents=(
                            # Qt 6 non-desktop should patch qmake script and target_qt.conf
                            PatchedFile(
                                filename="bin/target_qt.conf",
                                unpatched_content="Prefix=/Users/qt/work/install/target\n"
                                "HostPrefix=../../\n"
                                "HostData=target\n",
                                patched_content="Prefix={base_dir}{sep}6.1.2{sep}ios{sep}target\n"
                                "HostPrefix=../../macos\n"
                                "HostData=../ios\n",
                            ),
                            PatchedFile(
                                filename="bin/qmake",
                                unpatched_content="... blah blah blah ...\n"
                                "/Users/qt/work/install/bin\n"
                                "... blah blah blah ...\n",
                                patched_content="... blah blah blah ...\n"
                                "{base_dir}/6.1.2/macos/bin\n"
                                "... blah blah blah ...\n",
                            ),
                        ),
                    ),
                ]
            },
            re.compile(
                r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"WARNING : You are installing the ios version of Qt, which requires that the desktop version of Qt is "
                r"also installed. You can install it with the following command:\n"
                r"          `aqt install-qt mac desktop 6\.1\.2 clang_64`\n"
                r"INFO    : Downloading qtbase...\n"
                r"Finished installation of qtbase-mac-ios.7z in .*\n"
                r"INFO    : Patching .*6\.1\.2[/\\]ios[/\\]bin[/\\]qmake\n"
                r"INFO    : Patching .*6\.1\.2[/\\]ios[/\\]bin[/\\]target_qt.conf\n"
                r"INFO    : Finished installation\n"
                r"INFO    : Time elapsed: .* second"
            ),
        ),
        # --autodesktop test edited
        (
            "install-qt mac ios 6.1.2 --autodesktop".split(),
            "mac",
            "ios",
            "6.1.2",
            {"std": "ios", "desk": "clang_64"},
            {"std": "ios", "desk": "macos"},
            {
                "std": "mac_x64/ios/qt6_612/Updates.xml",
                "desk": "mac_x64/desktop/qt6_612/Updates.xml",
            },
            {
                "std": [
                    MockArchive(
                        filename_7z="qtbase-mac-ios.7z",
                        update_xml_name="qt.qt6.612.ios",
                        contents=(
                            PatchedFile(
                                filename="bin/target_qt.conf",
                                unpatched_content="Prefix=/Users/qt/work/install/target\n"
                                "HostPrefix=../../\n"
                                "HostData=target\n",
                                patched_content="Prefix={base_dir}{sep}6.1.2{sep}ios{sep}target\n"
                                "HostPrefix=../../macos\n"
                                "HostData=../ios\n",
                            ),
                            PatchedFile(
                                filename="bin/qmake",
                                unpatched_content="... blah blah blah ...\n"
                                "/Users/qt/work/install/bin\n"
                                "... blah blah blah ...\n",
                                patched_content="... blah blah blah ...\n"
                                "{base_dir}/6.1.2/macos/bin\n"
                                "... blah blah blah ...\n",
                            ),
                        ),
                    ),
                ],
                "desk": [plain_qt6base_archive("qt.qt6.612.clang_64", "clang_64", host="mac")],
            },
            re.compile(
                r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"INFO    : You are installing the ios version of Qt\n"
                r"INFO    : Downloading qtbase...\n"
                r"(?:.*\n)*?"
                r"INFO    : Patching .*?[/\\]6\.1\.2[/\\]ios[/\\]bin[/\\]qmake\n"
                r"INFO    : Patching .*?[/\\]6\.1\.2[/\\]ios[/\\]bin[/\\]target_qt.conf\n"
                r"INFO    : \n"
                r"INFO    : Autodesktop will now install mac desktop 6\.1\.2 clang_64 as required by ios\n"
                r"INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"INFO    : Downloading qtbase...\n"
                r"(?:.*\n)*$"
            ),
        ),
        (
            "install-qt windows desktop 6.2.4 wasm_32".split(),
            "windows",
            "desktop",
            "6.2.4",
            {"std": "wasm_32"},
            {"std": "wasm_32"},
            {"std": "windows_x86/desktop/qt6_624_wasm/Updates.xml"},
            {
                "std": [
                    MockArchive(
                        filename_7z="qtbase-windows-wasm_32.7z",
                        update_xml_name="qt.qt6.624.wasm_32",
                        contents=(
                            # Qt 6 non-desktop should patch qmake script and target_qt.conf
                            PatchedFile(
                                filename="bin/target_qt.conf",
                                unpatched_content="Prefix=/Users/qt/work/install/target\n"
                                "HostPrefix=../../\n"
                                "HostData=target\n",
                                patched_content="Prefix={base_dir}{sep}6.2.4{sep}wasm_32{sep}target\n"
                                "HostPrefix=../../mingw1234_64\n"
                                "HostData=../wasm_32\n",
                            ),
                            PatchedFile(
                                filename="bin/qmake.bat",
                                unpatched_content="... blah blah blah ...\n"
                                "/Users/qt/work/install/bin\n"
                                "... blah blah blah ...\n",
                                patched_content="... blah blah blah ...\n"
                                "{base_dir}\\6.2.4\\mingw1234_64\\bin\n"
                                "... blah blah blah ...\n",
                            ),
                            PatchedFile(
                                filename="bin/qtpaths.bat",
                                unpatched_content="... blah blah blah ...\n"
                                "/Users/qt/work/install/bin\n"
                                "... blah blah blah ...\n",
                                patched_content="... blah blah blah ...\n"
                                "{base_dir}\\6.2.4\\mingw1234_64\\bin\n"
                                "... blah blah blah ...\n",
                            ),
                        ),
                    ),
                ],
            },
            re.compile(
                r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"WARNING : You are installing the Qt6-WASM version of Qt, which requires that the desktop version of "
                r"Qt is also installed. You can install it with the following command:\n"
                r"          `aqt install-qt windows desktop 6\.2\.4 win64_mingw1234`\n"
                r"INFO    : Downloading qtbase...\n"
                r"Finished installation of qtbase-windows-wasm_32\.7z in .*\n"
                r"INFO    : Patching .*6\.2\.4[/\\]wasm_32[/\\]bin[/\\]qmake.bat\n"
                r"INFO    : Patching .*6\.2\.4[/\\]wasm_32[/\\]bin[/\\]qtpaths.bat\n"
                r"INFO    : Patching .*6\.2\.4[/\\]wasm_32[/\\]bin[/\\]target_qt.conf\n"
                r"INFO    : Finished installation\n"
                r"INFO    : Time elapsed: .* second"
            ),
        ),
        (
            # extensions availability: qtpdf and qtwebengine
            # add --keep to debug created mock archives.
            "install-qt windows desktop 6.8.1 win64_msvc2022_64 -m qtwebengine".split(),
            "windows",
            "desktop",
            "6.8.1",
            {"std": "win64_msvc2022_64", "extpdf": "win64_msvc2022_64", "extweb": "win64_msvc2022_64"},
            {"std": "msvc2022_64", "extpdf": "msvc2022_64", "extweb": "msvc2022_64"},
            {
                "std": "windows_x86/desktop/qt6_681/qt6_681/Updates.xml",
                "extpdf": "windows_x86/extensions/qtpdf/681/msvc2022_64/Updates.xml",
                "extweb": "windows_x86/extensions/qtwebengine/681/msvc2022_64/Updates.xml",
            },
            {
                "std": [
                    plain_qt6base_archive(
                        "qt.qt6.681.win64_msvc2022_64",
                        "Windows-Windows_11_23H2-X86_64",
                        host="Windows-Windows_11_23H2-MSVC2022",
                    )
                ],
                "extpdf": [
                    MockArchive(
                        filename_7z="qtpdf-Windows-Windows_11_23H2-MSVC2022-Windows-Windows_11_23H2-X86_64.7z",
                        update_xml_name="extensions.qtpdf.681.win64_msvc2022_64",
                        contents=(),
                        should_install=False,
                        extract_target="@TargetDir@/6.8.1/msvc2022_64",
                    ),
                ],
                "extweb": [
                    MockArchive(
                        filename_7z="qtwebengine-Windows-Windows_11_23H2-MSVC2022-Windows-Windows_11_23H2-X86_64.7z",
                        update_xml_name="extensions.qtwebengine.681.win64_msvc2022_64",
                        contents=(
                            PatchedFile(
                                filename="lib/Qt6WebEngineCore.prl",
                                unpatched_content="QMAKE_PRL_LIBS = -LC:/Users/qt/work/install/lib\n",
                                patched_content="QMAKE_PRL_LIBS = -L$$[QT_INSTALL_LIBS]\n",
                            ),
                        ),
                        should_install=True,
                        extract_target="@TargetDir@/6.8.1/msvc2022_64",
                    ),
                ],
            },
            re.compile(
                r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"INFO    : Found extension qtwebengine\n"
                r"INFO    : Found extension qtpdf\n"
                r"INFO    : Downloading qtbase...\n"
                r"Finished installation of "
                r"qtbase-Windows-Windows_11_23H2-MSVC2022-Windows-Windows_11_23H2-X86_64.7z in .*\n"
                r"INFO    : Downloading qtwebengine...\n"
                r"Finished installation of "
                r"qtwebengine-Windows-Windows_11_23H2-MSVC2022-Windows-Windows_11_23H2-X86_64.7z in .*\n"
                r"INFO    : Patching .*/6.8.1/msvc2022_64/lib/Qt6WebEngineCore.prl\n"
                r"INFO    : Finished installation\n"
                r"INFO    : Time elapsed: .* second"
            ),
        ),
        (  # extension availability: qtpdf only
            "install-qt windows desktop 6.8.1 win64_mingw -m qtpdf".split(),
            "windows",
            "desktop",
            "6.8.1",
            {"std": "win64_mingw", "extpdf": "win64_mingw"},
            {"std": "mingw_64", "extpdf": "mingw_64"},
            {
                "std": "windows_x86/desktop/qt6_681/qt6_681/Updates.xml",
                "extpdf": "windows_x86/extensions/qtpdf/681/mingw/Updates.xml",
            },
            {
                "std": [
                    plain_qt6base_archive(
                        "qt.qt6.681.win64_mingw",
                        "Windows-Windows_10_22H2-X86_64",
                        host="Windows-Windows_10_22H2-Mingw",
                    )
                ],
                "extpdf": [
                    MockArchive(
                        filename_7z="qtpdf-Windows-Windows_10_22H2-Mingw-Windows-Windows_10_22H2-X86_64.7z",
                        update_xml_name="extensions.qtpdf.681.win64_mingw",
                        contents=(),
                        should_install=False,
                        extract_target="@TargetDir@/6.8.1/mingw_64",
                    ),
                ],
            },
            re.compile(
                r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"INFO    : Found extension qtpdf\n"
                r"INFO    : Downloading qtbase...\n"
                r"Finished installation of qtbase-Windows-Windows_10_22H2-Mingw-Windows-Windows_10_22H2-X86_64.7z in .*\n"
                r"INFO    : Downloading qtpdf...\n"
                r"Finished installation of qtpdf-Windows-Windows_10_22H2-Mingw-Windows-Windows_10_22H2-X86_64.7z in .*\n"
                r"INFO    : Finished installation\n"
                r"INFO    : Time elapsed: .* second"
            ),
        ),
        (  # extensions availability: qtpdf and qtwebengine
            "install-qt windows desktop 6.10.0 win64_msvc2022_arm64_cross_compiled -m qtwebengine".split(),
            "windows",
            "desktop",
            "6.10.0",
            {
                "std": "win64_msvc2022_arm64_cross_compiled",
                "extpdf": "win64_msvc2022_arm64_cross_compiled",
                "extweb": "win64_msvc2022_arm64_cross_compiled",
            },
            {"std": "msvc2022_arm64", "extpdf": "msvc2022_arm64", "extweb": "msvc2022_arm64"},
            {
                "std": "windows_x86/desktop/qt6_6100/qt6_6100/Updates.xml",
                "extpdf": "windows_x86/extensions/qtpdf/6100/msvc2022_arm64/Updates.xml",
                "extweb": "windows_x86/extensions/qtwebengine/6100/msvc2022_arm64/Updates.xml",
            },
            {
                "std": [
                    MockArchive(
                        filename_7z="qtbase-Windows-Windows_11_24H2-MSVC2022-Windows-Windows_11_24H2-ARM64.7z",
                        update_xml_name="qt.qt6.6100.win64_msvc2022_arm64_cross_compiled",
                        contents=(
                            # Qt 6 non-desktop should patch qmake script and target_qt.conf
                            PatchedFile(
                                filename="bin/qmake.bat",
                                unpatched_content="... blah blah blah ...\n"
                                "/Users/qt/work/install/bin\n"
                                "... blah blah blah ...\n",
                                patched_content="... blah blah blah ...\n"
                                "{base_dir}\\6.10.0\\msvc2022_64\\bin\n"
                                "... blah blah blah ...\n",
                            ),
                            PatchedFile(
                                filename="bin/qtpaths.bat",
                                unpatched_content="... blah blah blah ...\n"
                                "/Users/qt/work/install/bin\n"
                                "... blah blah blah ...\n",
                                patched_content="... blah blah blah ...\n"
                                "{base_dir}\\6.10.0\\msvc2022_64\\bin\n"
                                "... blah blah blah ...\n",
                            ),
                            PatchedFile(
                                filename="bin/qmake6.bat",
                                unpatched_content="... blah blah blah ...\n"
                                "/Users/qt/work/install/bin\n"
                                "... blah blah blah ...\n",
                                patched_content="... blah blah blah ...\n"
                                "{base_dir}\\6.10.0\\msvc2022_64\\bin\n"
                                "... blah blah blah ...\n",
                            ),
                            PatchedFile(
                                filename="bin/qtpaths6.bat",
                                unpatched_content="... blah blah blah ...\n"
                                "/Users/qt/work/install/bin\n"
                                "... blah blah blah ...\n",
                                patched_content="... blah blah blah ...\n"
                                "{base_dir}\\6.10.0\\msvc2022_64\\bin\n"
                                "... blah blah blah ...\n",
                            ),
                            PatchedFile(
                                filename="bin/target_qt.conf",
                                unpatched_content="... blah blah blah ...\nHostPrefix=../../\n... blah blah blah ...\n",
                                patched_content="... blah blah blah ...\n"
                                "HostPrefix=../../msvc2022_64\n"
                                "... blah blah blah ...\n",
                            ),
                        ),
                    ),
                ],
                "extpdf": [
                    MockArchive(
                        filename_7z="qtpdf-Windows-Windows_11_24H2-MSVC2022-Windows-Windows_11_24H2-ARM64.7z",
                        update_xml_name="extensions.qtpdf.6100.win64_msvc2022_arm64_cross_compiled",
                        contents=(),
                        should_install=False,
                        extract_target="@TargetDir@/6.10.0/msvc2022_arm64",
                    ),
                ],
                "extweb": [
                    MockArchive(
                        filename_7z="qtwebengine-Windows-Windows_11_24H2-MSVC2022-Windows-Windows_11_24H2-ARM64.7z",
                        update_xml_name="extensions.qtwebengine.6100.win64_msvc2022_arm64_cross_compiled",
                        contents=(
                            PatchedFile(
                                filename="lib/Qt6WebEngineCore.prl",
                                unpatched_content="QMAKE_PRL_LIBS = -LC:/Users/qt/work/install/lib\n",
                                patched_content="QMAKE_PRL_LIBS = -L$$[QT_INSTALL_LIBS]\n",
                            ),
                        ),
                        should_install=True,
                        extract_target="@TargetDir@/6.10.0/msvc2022_arm64",
                    ),
                ],
            },
            re.compile(
                r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"WARNING : You are installing the MSVC Arm64 version of Qt, which requires that the desktop version of "
                r"Qt is also installed. You can install it with the following command:\n"
                r"          `aqt install-qt windows desktop 6\.10\.0 win64_msvc2022_64`\n"
                r"INFO    : Found extension qtwebengine\n"
                r"INFO    : Found extension qtpdf\n"
                r"INFO    : Downloading qtbase...\n"
                r"Finished installation of "
                r"qtbase-Windows-Windows_11_24H2-MSVC2022-Windows-Windows_11_24H2-ARM64.7z in .*\n"
                r"INFO    : Downloading qtwebengine...\n"
                r"Finished installation of "
                r"qtwebengine-Windows-Windows_11_24H2-MSVC2022-Windows-Windows_11_24H2-ARM64.7z in .*\n"
                r"INFO    : Patching .*/6.10.0/msvc2022_arm64/bin/qmake.bat\n"
                r"INFO    : Patching .*/6.10.0/msvc2022_arm64/bin/qtpaths.bat\n"
                r"INFO    : Patching .*/6.10.0/msvc2022_arm64/bin/qmake6.bat\n"
                r"INFO    : Patching .*/6.10.0/msvc2022_arm64/bin/qtpaths6.bat\n"
                r"INFO    : Patching .*/6.10.0/msvc2022_arm64/bin/target_qt.conf\n"
                r"INFO    : Patching .*/6.10.0/msvc2022_arm64/lib/Qt6WebEngineCore.prl\n"
                r"INFO    : Finished installation\n"
                r"INFO    : Time elapsed: .* second"
            ),
        ),
        (  # extensions availability: qtpdf and qtwebengine
            "install-qt windows_arm64 desktop 6.10.0 win64_msvc2022_arm64 -m qtwebengine".split(),
            "windows_arm64",
            "desktop",
            "6.10.0",
            {"std": "win64_msvc2022_arm64", "extpdf": "win64_msvc2022_arm64", "extweb": "win64_msvc2022_arm64"},
            {"std": "msvc2022_arm64", "extpdf": "msvc2022_arm64", "extweb": "msvc2022_arm64"},
            {
                "std": "windows_arm64/desktop/qt6_6100/qt6_6100/Updates.xml",
                "extpdf": "windows_arm64/extensions/qtpdf/6100/msvc2022_arm64/Updates.xml",
                "extweb": "windows_arm64/extensions/qtwebengine/6100/msvc2022_arm64/Updates.xml",
            },
            {
                "std": [
                    plain_qt6base_archive(
                        "qt.qt6.6100.win64_msvc2022_arm64",
                        "Windows-Windows_11_23H2-AARCH64",
                        host="Windows-Windows_11_23H2-MSVC2022",
                    )
                ],
                "extpdf": [
                    MockArchive(
                        filename_7z="qtpdf-Windows-Windows_11_24H2-MSVC2022-Windows-Windows_11_24H2-ARM64.7z",
                        update_xml_name="extensions.qtpdf.6100.win64_msvc2022_arm64",
                        contents=(),
                        should_install=False,
                        extract_target="@TargetDir@/6.10.0/msvc2022_arm64",
                    ),
                ],
                "extweb": [
                    MockArchive(
                        filename_7z="qtwebengine-Windows-Windows_11_24H2-MSVC2022-Windows-Windows_11_24H2-ARM64.7z",
                        update_xml_name="extensions.qtwebengine.6100.win64_msvc2022_arm64",
                        contents=(
                            PatchedFile(
                                filename="lib/Qt6WebEngineCore.prl",
                                unpatched_content="QMAKE_PRL_LIBS = -LC:/Users/qt/work/install/lib\n",
                                patched_content="QMAKE_PRL_LIBS = -L$$[QT_INSTALL_LIBS]\n",
                            ),
                        ),
                        should_install=True,
                        extract_target="@TargetDir@/6.10.0/msvc2022_arm64",
                    ),
                ],
            },
            re.compile(
                r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"INFO    : Found extension qtwebengine\n"
                r"INFO    : Found extension qtpdf\n"
                r"INFO    : Downloading qtbase...\n"
                r"Finished installation of "
                r"qtbase-Windows-Windows_11_23H2-MSVC2022-Windows-Windows_11_23H2-AARCH64.7z in .*\n"
                r"INFO    : Downloading qtwebengine...\n"
                r"Finished installation of "
                r"qtwebengine-Windows-Windows_11_24H2-MSVC2022-Windows-Windows_11_24H2-ARM64.7z in .*\n"
                r"INFO    : Patching .*/6.10.0/msvc2022_arm64/lib/Qt6WebEngineCore.prl\n"
                r"INFO    : Finished installation\n"
                r"INFO    : Time elapsed: .* second"
            ),
        ),
    ),
)
def test_install(
    monkeypatch,
    capsys,
    cmd: List[str],
    host: str,
    target: str,
    version: str,
    arch: Dict[str, str],
    arch_dir: Dict[str, str],
    updates_url: Dict[str, str],
    archives: Dict[str, List[MockArchive]],
    expect_out,  # type: re.Pattern
):
    # For convenience, fill in version and arch dir: prevents repetitive data declarations
    std_archives = archives["std"]
    for i in range(len(std_archives)):
        std_archives[i].version = version
        std_archives[i].arch_dir = arch_dir["std"]
    desktop_archives = archives.get("desk", [])
    for i in range(len(desktop_archives)):
        desktop_archives[i].version = version
        desktop_archives[i].arch_dir = arch_dir["desk"]
    extpdf_archives = archives.get("extpdf", [])
    for i in range(len(extpdf_archives)):
        extpdf_archives[i].version = version
        extpdf_archives[i].arch_dir = arch_dir["extpdf"]
    extweb_archives = archives.get("extweb", [])
    for i in range(len(extweb_archives)):
        extweb_archives[i].version = version
        extweb_archives[i].arch_dir = arch_dir["extweb"]

    mock_get_url, mock_download_archive = make_mock_geturl_download_archive(
        standard_archives=std_archives,
        desktop_archives=desktop_archives,
        extpdf_archives=extpdf_archives,
        extweb_archives=extweb_archives,
        standard_updates_url=updates_url.get("std", ""),
        desktop_updates_url=updates_url.get("desk", ""),
        extpdf_updates_url=updates_url.get("extpdf", ""),
        extweb_updates_url=updates_url.get("extweb", ""),
    )
    monkeypatch.setattr("aqt.archives.getUrl", mock_get_url)
    monkeypatch.setattr("aqt.helper.getUrl", mock_get_url)
    monkeypatch.setattr("aqt.installer.downloadBinaryFile", mock_download_archive)
    monkeypatch.setattr(
        "aqt.metadata.MetadataFactory.fetch_arches",
        lambda *args: [{"windows": "win64_mingw1234", "linux": "gcc_64", "mac": "clang_64"}[host]],
    )

    with TemporaryDirectory() as output_dir:
        cli = Cli()
        cli._setup_settings()

        assert 0 == cli.run(cmd + ["--outputdir", output_dir])

        out, err = capsys.readouterr()
        sys.stdout.write(out)
        sys.stderr.write(err)

        # Windows prints its paths with backslashes, and the expected lines name them with slashes
        if sys.platform == "win32":
            err = err.replace("\\", "/")
        assert expect_out.match(err)

        for key in arch_dir.keys():
            installed_path = Path(output_dir) / version / arch_dir[key]
            if version == "5.9.0":
                installed_path = Path(output_dir) / "5.9" / arch_dir[key]
            assert installed_path.is_dir()
            for archive in archives[key]:
                if not archive.should_install:
                    continue
                for patched_file in archive.contents:
                    file_path = installed_path / patched_file.filename
                    assert file_path.is_file()
                    if file_path.name == "qmake":
                        assert os.access(file_path, os.X_OK), "qmake file must be executable"

                    expect_content = patched_file.expected_content(base_dir=output_dir, sep=os.sep)
                    actual_content = file_path.read_text(encoding="utf_8")
                    assert actual_content == expect_content


@pytest.mark.parametrize(
    "version, str_version, wasm_arch, extract_target",
    [
        ("6.8.0", "680", "wasm_singlethread", False),
        ("6.10.1", "6101", "wasm_singlethread", True),
    ],
)
def test_install_qt6_wasm_autodesktop(monkeypatch, capsys, tmp_path, version, str_version, wasm_arch, extract_target):
    """Test installing Qt 6.8 WASM with autodesktop, which requires special handling for addons"""

    if sys.platform.startswith("linux"):
        platform_dir, platform_arch, desktop_arch_dir = "linux_x64", "linux_gcc_64", "gcc_64"
    elif sys.platform == "darwin":
        platform_dir, platform_arch, desktop_arch_dir = "mac_x64", "clang_64", "macos"
    else:
        platform_dir, platform_arch, desktop_arch_dir = "windows_x86", "win64_mingw", "mingw_64"

    def mock_get_url(url: str, *args, **kwargs) -> str:
        wasm_base = f"all_os/wasm/qt6_{str_version}/qt6_{str_version}_{wasm_arch}"
        desktop_base = f"{platform_dir}/desktop/qt6_{str_version}/qt6_{str_version}"

        if url.endswith(".sha256"):
            base = url[:-7]  # Remove .sha256
            if any(base.endswith(path) for path in [f"{wasm_base}/Updates.xml", f"{desktop_base}/Updates.xml"]):
                # For main Updates.xml files, read the appropriate file and generate its hash
                if "wasm" in base:
                    xml = (Path(__file__).parent / "data" / f"all_os-{str_version}-wasm-single-update.xml").read_text()
                else:
                    if platform_dir == "linux_x64":
                        xml = (Path(__file__).parent / "data" / f"linux-{str_version}-desktop-update.xml").read_text()
                    elif platform_dir == "mac_x64":
                        xml = (Path(__file__).parent / "data" / f"mac-{str_version}-desktop-update.xml").read_text()
                    else:
                        xml = (Path(__file__).parent / "data" / f"windows-{str_version}-desktop-update.xml").read_text()
                return f"{hashlib.sha256(bytes(xml, 'utf-8')).hexdigest()} Updates.xml"
            return f"{hashlib.sha256(b'mock').hexdigest()} {url.split('/')[-1][:-7]}"

        # Handle extension URLs for Qt 6.8
        if "/extensions/" in url:
            if url.endswith("Updates.xml"):
                return "<Updates></Updates>"
            if url.endswith(".sha256"):
                return f"{hashlib.sha256(b'mock').hexdigest()} Updates.xml"

        # Handle main Updates.xml files
        if url.endswith(f"{wasm_base}/Updates.xml"):
            return (Path(__file__).parent / "data" / f"all_os-{str_version}-wasm-single-update.xml").read_text()
        elif url.endswith(f"{desktop_base}/Updates.xml"):
            if platform_dir == "linux_x64":
                return (Path(__file__).parent / "data" / f"linux-{str_version}-desktop-update.xml").read_text()
            elif platform_dir == "mac_x64":
                return (Path(__file__).parent / "data" / f"mac-{str_version}-desktop-update.xml").read_text()
            else:
                return (Path(__file__).parent / "data" / f"windows-{str_version}-desktop-update.xml").read_text()

        assert False, f"No mocked url available for '{url}'"

    def mock_download_archive(url: str, out: Path, *args, **kwargs):
        # For unknown archives, create basic structure
        with py7zr.SevenZipFile(out, "w") as archive:
            if "qtbase" in url:
                # Determine if this is a desktop archive and get the appropriate arch
                arch_dir = wasm_arch
                for desk_indicator in ["gcc_64", "clang_64", "mingw"]:
                    if desk_indicator in url:
                        arch_dir = desktop_arch_dir
                        break

                # Set the appropriate path prefix
                prefix = "" if extract_target else f"{version}/{arch_dir}/"

                basic_files = {}
                if arch_dir == wasm_arch:
                    extension = ".bat" if platform_dir == "windows_x86" else ""
                    basic_files.update(
                        {
                            f"{prefix}bin/target_qt.conf": "Prefix=...\n",  # Basic config
                            f"{prefix}bin/qmake{extension}": f"echo Mock qmake{extension}\n",
                            f"{prefix}bin/qmake6{extension}": f"echo Mock qmake6{extension}\n",
                            f"{prefix}bin/qtpaths{extension}": f"echo Mock qtpaths{extension}\n",
                            f"{prefix}bin/qtpaths6{extension}": f"echo Mock qtpaths6{extension}\n",
                        }
                    )
                else:
                    basic_files.update(
                        {
                            f"{prefix}bin/dummy": "",  # dummy to get bin directory created
                        }
                    )

                for filepath, content in basic_files.items():
                    mockfile = tmp_path / Path(filepath).name
                    mockfile.write_text(content, encoding="utf-8")
                    archive.write(mockfile, filepath)

    # Setup mocks
    monkeypatch.setattr("aqt.archives.getUrl", mock_get_url)
    monkeypatch.setattr("aqt.helper.getUrl", mock_get_url)
    monkeypatch.setattr("aqt.metadata.getUrl", mock_get_url)
    monkeypatch.setattr("aqt.installer.downloadBinaryFile", mock_download_archive)

    # Run the installation
    # with TemporaryDirectory(delete=False) as output_dir:
    with TemporaryDirectory() as output_dir:
        cli = Cli()
        cli._setup_settings()

        result = cli.run(
            [
                "install-qt",
                "all_os",
                "wasm",
                version,
                wasm_arch,
                "-m",
                "qtcharts",
                "qtquick3d",
                "--autodesktop",
                "--outputdir",
                output_dir,
            ]
        )

        assert result == 0

    # Check output format
    # pytest option --capture=tee-sys can be used to also display to console even when test passes.
    out, err = capsys.readouterr()
    sys.stdout.write(out)
    sys.stderr.write(err)

    # Use regex that works for all platforms
    expected_pattern = re.compile(
        r"^INFO    : aqtinstall\(aqt\) v.*? on Python 3.*?\n"
        r"INFO    : You are installing the Qt6-WASM version of Qt\n"
        r"(?:INFO    : Found extension .*?\n)*"
        r"(?:INFO    : Downloading qt[^\n]*\n"
        r"Finished installation of .*?\.7z in \d+\.\d+\n)*"
        rf"(?:INFO    : Patching .*[/\\]{re.escape(version)}[/\\]wasm_singlethread[/\\]bin[/\\]"
        r"(?:qmake(?:6)?(?:\.bat)?|qtpaths(?:6)?(?:\.bat)?|target_qt\.conf)\n)*"
        r"INFO    : \n"
        rf"INFO    : Autodesktop will now install (?:linux|mac|windows) desktop {re.escape(version)} {platform_arch}"
        r" as required by Qt6-WASM\n"
        r"INFO    : aqtinstall\(aqt\) v.*? on Python 3.*?\n"
        r"(?:INFO    : Found extension .*?\n)*"
        r"(?:INFO    : Downloading (?:qt[^\n]*|icu[^\n]*|MinGW[^\n]*|d3dcompiler[^\n]*|opengl32sw[^\n]*)\n"
        r"Finished installation of .*?\.7z in \d+\.\d+\n)*"
        r"INFO    : Finished installation\n"
        r"INFO    : Time elapsed: \d+\.\d+ second\n$"
    )

    assert expected_pattern.match(err)


@pytest.mark.parametrize(
    "cmd, xml_file, expected",
    (
        (
            "install-qt windows desktop 5.16.0 win32_mingw73",
            None,
            "ERROR   : Failed to locate XML data for Qt version '5.16.0'.\n"
            "==============================Suggested follow-up:==============================\n"
            "* Please use 'aqt list-qt windows desktop' to show versions available.\n",
        ),
        (
            "install-qt windows desktop 5.15.0 bad_arch",
            "windows-5150-update.xml",
            "ERROR   : The packages ['qt_base'] were not found while parsing XML of package information!\n"
            "==============================Suggested follow-up:==============================\n"
            "* Please use 'aqt list-qt windows desktop --arch 5.15.0' to show architectures available.\n",
        ),
        (
            "install-qt windows desktop 5.15.0 win32_mingw73 -m nonexistent foo",
            "windows-5150-update.xml",
            "ERROR   : The packages ['foo', 'nonexistent', 'qt_base'] were not found"
            " while parsing XML of package information!\n"
            "==============================Suggested follow-up:==============================\n"
            "* Please use 'aqt list-qt windows desktop --arch 5.15.0' to show architectures available.\n"
            "* Please use 'aqt list-qt windows desktop --modules 5.15.0 <arch>' to show modules available.\n",
        ),
        (
            "install-doc windows desktop 5.15.0 -m nonexistent foo",
            "windows-5152-src-doc-example-update.xml",
            "WARNING : The parameter 'target' with value 'desktop' is deprecated"
            " and marked for removal in a future "
            "version of aqt.\n"
            "In the future, please omit this parameter.\n"
            "ERROR   : The packages ['doc', 'foo', 'nonexistent'] were not found"
            " while parsing XML of package information!\n"
            "==============================Suggested follow-up:==============================\n"
            "* Please use 'aqt list-doc windows 5.15.0 --modules' to show modules available.\n",
        ),
        (
            "install-doc windows 5.15.0 -m nonexistent foo",
            "windows-5152-src-doc-example-update.xml",
            "ERROR   : The packages ['doc', 'foo', 'nonexistent'] were not found"
            " while parsing XML of package information!\n"
            "==============================Suggested follow-up:==============================\n"
            "* Please use 'aqt list-doc windows 5.15.0 --modules' to show modules available.\n",
        ),
        (
            "install-example windows 5.15.0 -m nonexistent foo",
            "windows-5152-src-doc-example-update.xml",
            "ERROR   : The packages ['examples', 'foo', 'nonexistent'] were not found"
            " while parsing XML of package information!\n"
            "==============================Suggested follow-up:==============================\n"
            "* Please use 'aqt list-example windows 5.15.0 --modules' to show modules available.\n",
        ),
        (
            "install-tool windows desktop tools_vcredist nonexistent",
            "windows-desktop-tools_vcredist-update.xml",
            "ERROR   : The package 'nonexistent' was not found while parsing XML of package information!\n"
            "==============================Suggested follow-up:==============================\n"
            "* Please use 'aqt list-tool windows desktop tools_vcredist' to show tool variants available.\n",
        ),
        (
            "install-tool windows desktop tools_nonexistent nonexistent",
            None,
            "ERROR   : Failed to locate XML data for the tool 'tools_nonexistent'.\n"
            "==============================Suggested follow-up:==============================\n"
            "* Please use 'aqt list-tool windows desktop' to show tools available.\n",
        ),
        (
            "install-tool windows desktop tools_nonexistent",
            None,
            "ERROR   : Failed to locate XML data for the tool 'tools_nonexistent'.\n"
            "==============================Suggested follow-up:==============================\n"
            "* Please use 'aqt list-tool windows desktop' to check what tools are available.\n",
        ),
    ),
)
def test_install_nonexistent_archives(monkeypatch, capsys, cmd, xml_file: Optional[str], expected):
    xml = (Path(__file__).parent / "data" / xml_file).read_text("utf-8") if xml_file else ""

    def mock_get_url(url, *args, **kwargs):
        if not xml_file:
            raise FileNotOnServer(f"Failed to retrieve file at {url}\nServer response code: 404, reason: Not Found")
        return xml

    monkeypatch.setattr("aqt.archives.getUrl", mock_get_url)
    monkeypatch.setattr(
        "aqt.archives.get_hash",
        lambda *args, **kwargs: hashlib.sha256(bytes(xml, "utf-8")).hexdigest(),
    )
    monkeypatch.setattr(
        "aqt.metadata.get_hash",
        lambda *args, **kwargs: hashlib.sha256(bytes(xml, "utf-8")).hexdigest(),
    )
    monkeypatch.setattr("aqt.metadata.getUrl", mock_get_url)

    cli = Cli()
    cli._setup_settings()
    assert cli.run(cmd.split()) == 1

    out, err = capsys.readouterr()
    actual = err[err.index("\n") + 1 :]
    assert actual == expected, "{0} != {1}".format(actual, expected)


def file_in_use_error(filename: str) -> PermissionError:
    """The error Windows gives for a file that another program holds open"""
    error = PermissionError(errno.EACCES, "The process cannot access the file", filename)
    error.winerror = 32
    return error


@pytest.mark.parametrize(
    "exception, settings_file, expect_end_msg, expect_return",
    (
        (
            RuntimeError(),
            "../aqt/settings.ini",
            "===========================PLEASE FILE A BUG REPORT===========================\n"
            "You have discovered a bug in aqt.\n"
            "Please file a bug report at https://github.com/omergoktas/aqtinstall/issues\n"
            "Please remember to include a copy of this program's output in your report.",
            Cli.UNHANDLED_EXCEPTION_CODE,
        ),
        (
            KeyboardInterrupt(),
            "../aqt/settings.ini",
            "WARNING : Caught KeyboardInterrupt, terminating installer workers\n"
            "ERROR   : Installer halted by keyboard interrupt.",
            1,
        ),
        (
            MemoryError(),
            "../aqt/settings.ini",
            "WARNING : Caught MemoryError, terminating installer workers\n"
            "ERROR   : Out of memory when downloading and extracting archives in parallel.\n"
            "==============================Suggested follow-up:==============================\n"
            "* Please reduce your 'concurrency' setting (see "
            "https://aqtinstall.readthedocs.io/en/stable/configuration.html#configuration)\n"
            "* Please try using the '--external' flag to specify an alternate 7z extraction tool "
            "(see https://aqtinstall.readthedocs.io/en/latest/cli.html#cmdoption-list-tool-external)",
            1,
        ),
        (
            MemoryError(),
            "data/settings_no_concurrency.ini",
            "WARNING : Caught MemoryError, terminating installer workers\n"
            "ERROR   : Out of memory when downloading and extracting archives.\n"
            "==============================Suggested follow-up:==============================\n"
            "* Please free up more memory.\n"
            "* Please try using the '--external' flag to specify an alternate 7z extraction tool "
            "(see https://aqtinstall.readthedocs.io/en/latest/cli.html#cmdoption-list-tool-external)",
            1,
        ),
        (
            OSError(errno.ENOSPC, "No space left on device"),
            "../aqt/settings.ini",
            "WARNING : Caught OSError, terminating installer workers\n"
            "ERROR   : Insufficient disk space to complete installation.\n"
            "==============================Suggested follow-up:==============================\n"
            "* Check available disk space.\n"
            "* Check size requirements for installation.",
            1,
        ),
        (
            OSError(),
            "../aqt/settings.ini",
            "===========================PLEASE FILE A BUG REPORT===========================\n"
            "You have discovered a bug in aqt.\n"
            "Please file a bug report at https://github.com/omergoktas/aqtinstall/issues\n"
            "Please remember to include a copy of this program's output in your report.",
            Cli.UNHANDLED_EXCEPTION_CODE,
        ),
        (
            PermissionError(),
            "../aqt/settings.ini",
            "WARNING : Caught PermissionError, terminating installer workers\n"
            "ERROR   : Failed to write to base directory at CWD\n"
            "==============================Suggested follow-up:==============================\n"
            "* Check that the destination is writable and does not already contain files owned by another user.",
            1,
        ),
        (
            PermissionError(errno.EACCES, "Permission denied", "/qt/6.1.0/mingw81_64/bin/Qt6Core.dll"),
            "../aqt/settings.ini",
            "WARNING : Caught PermissionError, terminating installer workers\n"
            "ERROR   : Failed to write to base directory at CWD: "
            "Permission denied: '/qt/6.1.0/mingw81_64/bin/Qt6Core.dll'\n"
            "==============================Suggested follow-up:==============================\n"
            "* Check that the destination is writable and does not already contain files owned by another user.",
            1,
        ),
        (
            file_in_use_error("C:/Qt/6.1.0/mingw81_64/bin/Qt6Core.dll"),
            "../aqt/settings.ini",
            "WARNING : Caught PermissionError, terminating installer workers\n"
            "ERROR   : Failed to write to base directory at CWD: "
            "The file is in use by another program: 'C:/Qt/6.1.0/mingw81_64/bin/Qt6Core.dll'\n"
            "==============================Suggested follow-up:==============================\n"
            "* Close the program that uses the file, such as a running Qt app or Qt Creator.\n"
            "* Check that the destination is writable and does not already contain files owned by another user.",
            1,
        ),
    ),
)
def test_install_pool_exception(monkeypatch, tmp_path, capsys, exception, settings_file, expect_end_msg, expect_return):
    monkeypatch.chdir(tmp_path)

    def mock_installer_func(*args):
        raise exception

    host, target, ver, arch = "windows", "desktop", "6.1.0", "win64_mingw81"
    updates_url = "windows_x86/desktop/qt6_610/Updates.xml"
    archives = [plain_qt6base_archive("qt.qt6.610.win64_mingw81", "win64_mingw81")]

    cmd = ["install-qt", host, target, ver, arch]
    mock_get_url, mock_download_archive = make_mock_geturl_download_archive(
        standard_archives=archives, standard_updates_url=updates_url
    )
    monkeypatch.setattr("aqt.archives.getUrl", mock_get_url)
    monkeypatch.setattr("aqt.helper.getUrl", mock_get_url)
    monkeypatch.setattr("aqt.installer.installer", mock_installer_func)

    Settings.load_settings(str(Path(__file__).parent / settings_file))
    cli = Cli()
    assert expect_return == cli.run(cmd)
    out, err = capsys.readouterr()
    assert err.rstrip().endswith(expect_end_msg.replace("CWD", os.getcwd()))


def test_install_installer_archive_extraction_err(monkeypatch):
    def mock_extractor_that_fails(*args, **kwargs):
        raise subprocess.CalledProcessError(returncode=1, cmd="some command", output="out", stderr="err")

    monkeypatch.setattr("aqt.installer.get_hash", lambda *args, **kwargs: "")
    monkeypatch.setattr("aqt.installer.downloadBinaryFile", lambda *args: None)
    monkeypatch.setattr("aqt.installer.subprocess.run", mock_extractor_that_fails)

    with pytest.raises(ArchiveExtractionError) as err, TemporaryDirectory() as temp_dir:
        with open(Path(temp_dir) / "archive", "wb") as f:
            f.write(SEVENZIP_SIGNATURE)
        installer(
            qt_package=QtPackage(
                "name",
                "base_url",
                "archive_path",
                "archive",
                "archive_install_path",
                "package_desc",
                "pkg_update_name",
            ),
            base_dir=temp_dir,
            command="some_nonexistent_7z_extractor",
            queue=MockMultiprocessingManager.Queue(),
            archive_dest=Path(temp_dir),
            settings_ini=Settings.configfile,
            keep=False,
        )
    assert err.type == ArchiveExtractionError
    err_msg = format(err.value).rstrip()
    assert err_msg == "Extraction error: 1\nout\nerr"


@pytest.mark.parametrize(
    "cmd, host, target, version, arch, arch_dir, base_url, updates_url, archives, expect_out",
    (
        (
            "install-tool linux desktop tools_qtcreator qt.tools.qtcreator".split(),
            "linux",
            "desktop",
            "1.2.3-0-197001020304",
            "",
            "",
            "https://www.alt.qt.mirror.com",
            "linux_x64/desktop/tools_qtcreator/Updates.xml",
            [tool_archive("linux", "tools_qtcreator", "qt.tools.qtcreator")],
            re.compile(
                r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"INFO    : Downloading qt.tools.qtcreator...\n"
                r"Finished installation of tools_qtcreator-linux-qt.tools.qtcreator.7z in .*\n"
                r"INFO    : Finished installation\n"
                r"INFO    : Time elapsed: .* second"
            ),
        ),
        (
            "install-qt windows desktop 5.12 win32_mingw73".split(),
            "windows",
            "desktop",
            "5.12.10",
            "win32_mingw73",
            "mingw73_32",
            "https://www.alt.qt.mirror.com",
            "windows_x86/desktop/qt5_51210/Updates.xml",
            [plain_qtbase_archive("qt.qt5.51210.win32_mingw73", "win32_mingw73")],
            re.compile(
                r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"INFO    : Resolved spec '5\.12' to 5\.12\.10\n"
                r"INFO    : Downloading qtbase\.\.\.\n"
                r"Finished installation of qtbase-windows-win32_mingw73\.7z in .*\n"
                r"INFO    : Finished installation\n"
                r"INFO    : Time elapsed: .* second"
            ),
        ),
        (
            "install-qt linux_arm64 desktop 6.7 linux_gcc_arm64".split(),
            "linux_arm64",
            "desktop",
            "6.7.0",
            "linux_gcc_arm64",
            "gcc_arm64",
            "https://www.alt.qt.mirror.com",
            "linux_arm64/desktop/qt6_670/Updates.xml",
            [plain_qt6base_archive("qt.qt6.670.linux_gcc_arm64", "linux_gcc_arm64", host="linux_arm64")],
            re.compile(
                r"^INFO    : aqtinstall\(aqt\) v.* on Python 3.*\n"
                r"INFO    : Resolved spec '6\.7' to 6\.7\.0\n"
                r"INFO    : Downloading qtbase\.\.\.\n"
                r"Finished installation of qtbase-linux_arm64-linux_gcc_arm64\.7z in .*\n"
                r"INFO    : Finished installation\n"
                r"INFO    : Time elapsed: .* second"
            ),
        ),
    ),
)
def test_installer_passes_base_to_metadatafactory(
    monkeypatch,
    capsys,
    cmd: List[str],
    host: str,
    target: str,
    version: str,
    arch: str,
    arch_dir: str,
    base_url: str,
    updates_url: str,
    archives: List[MockArchive],
    expect_out,  # type: re.Pattern
):
    # For convenience, fill in version and arch dir: prevents repetitive data declarations
    for i in range(len(archives)):
        archives[i].version = version
        archives[i].arch_dir = arch_dir

    basic_mock_get_url, mock_download_archive = make_mock_geturl_download_archive(
        standard_archives=archives, standard_updates_url=updates_url
    )

    def mock_get_url(url: str, *args, **kwargs) -> str:
        # If we are fetching an index.html file, get it from tests/data/
        if host == "linux_arm64":
            repo_dir = "linux_arm64"
        elif host == "windows":
            repo_dir = "windows_x86"
        else:
            repo_dir = f"{host}_x64"
        if url == f"{base_url}/online/qtsdkrepository/{repo_dir}/{target}/":
            return (Path(__file__).parent / "data" / f"{host}-{target}.html").read_text("utf-8")

        # Intercept and check the base url, but only if it's not a hash.
        # Hashes must come from trusted mirrors only.
        if not url.endswith(".sha256"):
            assert url.startswith(base_url)

        return basic_mock_get_url(url, *args, **kwargs)

    monkeypatch.setattr("aqt.archives.getUrl", mock_get_url)
    monkeypatch.setattr("aqt.helper.getUrl", mock_get_url)
    monkeypatch.setattr("aqt.installer.downloadBinaryFile", mock_download_archive)

    monkeypatch.setattr("aqt.metadata.getUrl", mock_get_url)

    with TemporaryDirectory() as output_dir:
        cli = Cli()
        cli._setup_settings()

        assert 0 == cli.run(cmd + ["--base", base_url, "--outputdir", output_dir])

        out, err = capsys.readouterr()
        sys.stdout.write(out)
        sys.stderr.write(err)

        assert expect_out.match(err), err


def test_is_7zfile_detects_signature_even_if_is_zipfile(tmp_path, monkeypatch):
    """Qt .7z archives can false-positive zipfile.is_zipfile on CPython < 3.14 (#1042)."""
    from aqt.installer import _is_7zfile

    archive = tmp_path / "oddly-named.zip"
    archive.write_bytes(SEVENZIP_SIGNATURE + b"\x00" * 20)
    monkeypatch.setattr("aqt.installer.zipfile.is_zipfile", lambda p: True)
    assert _is_7zfile(archive) is True


def test_is_7zfile_rejects_real_zip(tmp_path):
    import zipfile as zf

    from aqt.installer import _is_7zfile

    archive = tmp_path / "payload.zip"
    with zf.ZipFile(archive, "w") as z:
        z.writestr("hello.txt", "hi")
    assert _is_7zfile(archive) is False


def test_is_7zfile_missing_file(tmp_path):
    from aqt.installer import _is_7zfile

    assert _is_7zfile(tmp_path / "does-not-exist.7z") is False


def test_install_installer_unrecognized_archive_format(monkeypatch):
    monkeypatch.setattr("aqt.installer.get_hash", lambda *args, **kwargs: "")
    monkeypatch.setattr("aqt.installer.downloadBinaryFile", lambda *args: None)

    with pytest.raises(ArchiveExtractionError) as err, TemporaryDirectory() as temp_dir:
        (Path(temp_dir) / "archive").write_bytes(b"not an archive")
        installer(
            qt_package=QtPackage(
                "name",
                "base_url",
                "archive_path",
                "archive",
                "archive_install_path",
                "package_desc",
                "pkg_update_name",
            ),
            base_dir=temp_dir,
            command=None,
            queue=MockMultiprocessingManager.Queue(),
            archive_dest=Path(temp_dir),
            settings_ini=Settings.configfile,
            keep=False,
        )
    assert "unrecognized archive format" in format(err.value)


@pytest.mark.parametrize(
    "content, looks_like_zip, command, expected_route",
    (
        # zipfile.is_zipfile() takes some 7z archives for zip files on CPython before 3.14 (#1042)
        (SEVENZIP_SIGNATURE + b"\x00" * 20, True, None, "py7zr"),
        (SEVENZIP_SIGNATURE + b"\x00" * 20, True, "7z", "external"),
        (b"a zip archive", True, "7z", "zip"),
        # The external tool gets what is not recognized here
        (b"some other format", False, "7z", "external"),
    ),
)
def test_install_installer_archive_route(monkeypatch, content, looks_like_zip, command, expected_route):
    routes = []

    def archive_class(route):
        class Archive:
            def __init__(self, *args, **kwargs):
                routes.append(route)

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def extractall(self, path):
                pass

            def list(self):
                return []

            def namelist(self):
                return []

        return Archive

    def mock_external_extractor(*args, **kwargs):
        routes.append("external")
        return subprocess.CompletedProcess(args=args, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("aqt.installer.get_hash", lambda *args, **kwargs: "")
    monkeypatch.setattr("aqt.installer.downloadBinaryFile", lambda *args: None)
    monkeypatch.setattr("aqt.installer.zipfile.is_zipfile", lambda path: looks_like_zip)
    monkeypatch.setattr("aqt.installer.zipfile.ZipFile", archive_class("zip"))
    monkeypatch.setattr("aqt.installer.py7zr.SevenZipFile", archive_class("py7zr"))
    monkeypatch.setattr("aqt.installer.subprocess.run", mock_external_extractor)

    with TemporaryDirectory() as temp_dir:
        (Path(temp_dir) / "archive").write_bytes(content)
        installer(
            qt_package=QtPackage(
                "name",
                "base_url",
                "archive_path",
                "archive",
                "archive_install_path",
                "package_desc",
                "pkg_update_name",
            ),
            base_dir=temp_dir,
            command=command,
            queue=MockMultiprocessingManager.Queue(),
            archive_dest=Path(temp_dir),
            settings_ini=Settings.configfile,
            keep=False,
        )
    assert routes == [expected_route]


def make_one_file_archive(folder: Path) -> QtPackage:
    """Makes a 7z archive that holds one file, and the package that names it"""
    with py7zr.SevenZipFile(folder / "made.7z", "w") as szf:
        szf.writestr(b"a tool", "6.9.9/gcc_64/bin/tool")
    return QtPackage(
        "qtbase", "base_url", "online/qtsdkrepository/archive.7z", "archive.7z", "", "package_desc", "pkg_update_name"
    )


def install_one_file_archive(
    monkeypatch, folder: Path, qt_package: QtPackage, keep: bool = False, digest: Any = ""
) -> List[str]:
    """Installs the archive into the folder's `out`, and returns what happened, in order"""
    happened: List[str] = []

    def mock_download(url, out, *args):
        happened.append("downloaded")
        shutil.copy(folder / "made.7z", out)

    monkeypatch.setattr("aqt.installer.get_hash", lambda *args, **kwargs: digest)
    monkeypatch.setattr("aqt.installer.downloadBinaryFile", mock_download)
    run_installer([qt_package], str(folder / "out"), None, keep, folder)
    return happened


def test_install_installer_leaves_an_archive_another_install_still_unpacks(monkeypatch, tmp_path):
    qt_package = make_one_file_archive(tmp_path)
    unlink = os.unlink

    def shared(path, *args, **kwargs) -> None:
        if str(path).endswith(qt_package.archive):
            raise file_in_use_error(str(path))
        unlink(path, *args, **kwargs)

    monkeypatch.setattr("aqt.installer.os.unlink", shared)
    assert install_one_file_archive(monkeypatch, tmp_path, qt_package) == ["downloaded"]
    assert (tmp_path / "out" / "6.9.9" / "gcc_64" / "bin" / "tool").read_bytes() == b"a tool"
    assert (tmp_path / qt_package.archive).exists()


def test_install_installer_passes_over_an_archive_installed_already(monkeypatch, tmp_path):
    qt_package = make_one_file_archive(tmp_path)
    tool = tmp_path / "out" / "6.9.9" / "gcc_64" / "bin" / "tool"
    assert install_one_file_archive(monkeypatch, tmp_path, qt_package) == ["downloaded"]
    assert tool.read_bytes() == b"a tool"
    # A second run finds the archive installed, and downloads nothing
    assert install_one_file_archive(monkeypatch, tmp_path, qt_package) == []
    # Nor when it is to be kept: --keep keeps what a run downloads
    assert install_one_file_archive(monkeypatch, tmp_path, qt_package, keep=True) == []
    # Once its file is gone, the archive is installed anew
    tool.unlink()
    assert install_one_file_archive(monkeypatch, tmp_path, qt_package) == ["downloaded"]
    assert tool.read_bytes() == b"a tool"


def test_install_installer_takes_a_kept_archive_from_the_archive_folder(monkeypatch, tmp_path):
    qt_package = make_one_file_archive(tmp_path)
    made = (tmp_path / "made.7z").read_bytes()
    tool = tmp_path / "out" / "6.9.9" / "gcc_64" / "bin" / "tool"
    # Without a checksum from the server, a kept archive is downloaded as before
    assert install_one_file_archive(monkeypatch, tmp_path, qt_package, keep=True) == ["downloaded"]
    assert (tmp_path / "archive.7z").read_bytes() == made

    def install_with_hash(digest: bytes) -> List[str]:
        return install_one_file_archive(monkeypatch, tmp_path, qt_package, keep=True, digest=digest)

    right = hashlib.sha256(made).digest()
    # Installed: nothing to do
    assert install_with_hash(right) == []
    # Not installed, with the kept archive: installed from it, with no download
    tool.unlink()
    assert install_with_hash(right) == []
    assert tool.read_bytes() == b"a tool"
    # A kept archive whose checksum differs is downloaded again
    (tmp_path / "archive.7z").write_bytes(b"not the archive")
    tool.unlink()
    assert install_with_hash(right) == ["downloaded"]
    assert (tmp_path / "archive.7z").read_bytes() == made
    assert tool.read_bytes() == b"a tool"


def install_archive(monkeypatch, folder: Path, name: str, files: Dict[str, Optional[bytes]], **facts) -> QtPackage:
    """Makes a 7z archive that holds `files`, a folder where the content is None, installs it
    into the folder's `out` as part of the Qt build in 6.9.9/gcc_64, and returns the package
    that names it"""
    made = folder / "made"
    (made / "empty").mkdir(parents=True, exist_ok=True)
    with py7zr.SevenZipFile(made / f"{name}.7z", "w") as szf:
        for path, content in files.items():
            if content is None:
                szf.write(made / "empty", path)
            else:
                szf.writestr(content, path)
    qt_package = QtPackage(
        name,
        "base_url",
        f"online/qtsdkrepository/{name}.7z",
        f"{name}.7z",
        facts.get("into", ""),
        "package_desc",
        "pkg_update_name",
        module=facts.get("module", ""),
        archives_of_package=facts.get("archives_of_package", 1),
        qt_folder=facts.get("qt_folder", "6.9.9/gcc_64"),
    )
    monkeypatch.setattr("aqt.installer.get_hash", lambda *args, **kwargs: "")
    monkeypatch.setattr("aqt.installer.downloadBinaryFile", lambda url, out, *args: shutil.copy(made / f"{name}.7z", out))
    installer(
        qt_package=qt_package,
        base_dir=str(folder / "out"),
        command=None,
        queue=MockMultiprocessingManager.Queue(),
        archive_dest=folder,
        settings_ini=Settings.configfile,
        keep=False,
    )
    return qt_package


def install_qt_with_a_module(monkeypatch, folder: Path) -> Path:
    """Installs a Qt of one archive and a module of two, which share a file with it, and
    returns the folder of the Qt"""
    install_archive(
        monkeypatch,
        folder,
        "qtbase",
        {"6.9.9/gcc_64/bin/tool": b"a tool", "6.9.9/gcc_64/lib/shared": b"shared", "6.9.9/gcc_64/both": None},
    )
    install_archive(
        monkeypatch,
        folder,
        "qtextra",
        {"6.9.9/gcc_64/lib/libextra": b"extra", "6.9.9/gcc_64/lib/shared": b"shared"},
        module="qtextra",
        archives_of_package=2,
    )
    install_archive(
        monkeypatch,
        folder,
        "qtextra-qml",
        {
            "6.9.9/gcc_64/qml/Extra/deep/qmldir": b"module Extra",
            "6.9.9/gcc_64/plugins/extra/empty": None,
            "6.9.9/gcc_64/both": None,
        },
        module="qtextra",
        archives_of_package=2,
    )
    return folder / "out" / "6.9.9" / "gcc_64"


def records_of(folder: Path) -> List[str]:
    records = (folder / "out" / ".aqtinstall").glob("*.7z.*")
    return sorted(record.name.split(".7z.")[0] + record.suffix for record in records)


def test_installed_qt_tells_the_builds_and_their_modules(monkeypatch, tmp_path):
    out = str(tmp_path / "out")
    assert installed_qt(out) == {}
    install_archive(monkeypatch, tmp_path, "qtbase", {"6.9.9/gcc_64/bin/tool": b"a tool"})
    assert installed_qt(out) == {"6.9.9/gcc_64": {"": True}}
    # A module with one of its two archives is not there in full
    install_archive(
        monkeypatch, tmp_path, "qtextra", {"6.9.9/gcc_64/lib/libextra": b"extra"}, module="qtextra", archives_of_package=2
    )
    assert installed_qt(out) == {"6.9.9/gcc_64": {"": True, "qtextra": False}}
    install_archive(
        monkeypatch, tmp_path, "qtextra-qml", {"6.9.9/gcc_64/qml/qmldir": b""}, module="qtextra", archives_of_package=2
    )
    assert installed_qt(out) == {"6.9.9/gcc_64": {"": True, "qtextra": True}}
    # A part whose files are gone is not installed
    shutil.rmtree(tmp_path / "out" / "6.9.9" / "gcc_64" / "bin")
    assert installed_qt(out) == {"6.9.9/gcc_64": {"": False, "qtextra": True}}
    # A part whose record lost the list of its files is not installed either, as install-qt sees it
    for files_list in (tmp_path / "out" / ".aqtinstall").glob("qtextra-qml*.files"):
        files_list.unlink()
    assert installed_qt(out) == {"6.9.9/gcc_64": {"": False, "qtextra": False}}


def test_uninstall_qt_removes_a_module_and_nothing_else(monkeypatch, tmp_path):
    qt = install_qt_with_a_module(monkeypatch, tmp_path)
    out = str(tmp_path / "out")
    (qt / "lib" / "made-later").write_bytes(b"not from an archive")
    os.chmod(qt / "lib" / "libextra", stat.S_IREAD)
    assert records_of(tmp_path) == [
        "qtbase.files",
        "qtbase.json",
        "qtextra-qml.files",
        "qtextra-qml.json",
        "qtextra.files",
        "qtextra.json",
    ]

    uninstall_qt(out, "6.9.9/gcc_64", ["qtextra"])

    # The module's files are gone, with the folders they leave empty
    assert not (qt / "lib" / "libextra").exists()
    assert not (qt / "qml").exists()
    # So is the empty folder that the module brought, but not the one that Qt itself brought too
    assert not (qt / "plugins").exists()
    assert (qt / "both").is_dir()
    # What Qt itself brought stays, the file that the module brought too included
    assert (qt / "bin" / "tool").read_bytes() == b"a tool"
    assert (qt / "lib" / "shared").read_bytes() == b"shared"
    assert (qt / "lib" / "made-later").exists()
    assert records_of(tmp_path) == ["qtbase.files", "qtbase.json"]
    assert installed_qt(out) == {"6.9.9/gcc_64": {"": True}}
    # The module installs again afterwards
    install_archive(monkeypatch, tmp_path, "qtextra", {"6.9.9/gcc_64/lib/libextra": b"extra"}, module="qtextra")
    assert (qt / "lib" / "libextra").read_bytes() == b"extra"


def test_uninstall_qt_of_a_module_that_is_not_there_changes_nothing(monkeypatch, tmp_path, capsys):
    qt = install_qt_with_a_module(monkeypatch, tmp_path)
    before = sorted(path for path in qt.rglob("*"))
    uninstall_qt(str(tmp_path / "out"), "6.9.9/gcc_64", ["qtother"])
    assert "qtother is not recorded as installed" in capsys.readouterr().err
    # An empty list of modules is no request to remove the whole Qt, and neither is an empty name
    uninstall_qt(str(tmp_path / "out"), "6.9.9/gcc_64", [])
    with pytest.raises(CliInputError):
        uninstall_qt(str(tmp_path / "out"), "6.9.9/gcc_64", [""])
    assert sorted(path for path in qt.rglob("*")) == before
    cli = Cli()
    cli._setup_settings()
    with pytest.raises(SystemExit):
        cli.run(["uninstall-qt", "linux", "desktop", "6.9.9", "gcc_64", "--outputdir", str(tmp_path / "out"), "-m"])
    assert sorted(path for path in qt.rglob("*")) == before
    assert len(records_of(tmp_path)) == 6


def test_uninstall_qt_removes_no_file_outside_the_qt(monkeypatch, tmp_path):
    qt = install_qt_with_a_module(monkeypatch, tmp_path)
    outside = tmp_path / "out" / "outside"
    outside.write_bytes(b"not Qt's")
    for files_list in (tmp_path / "out" / ".aqtinstall").glob("qtextra.7z.*.files"):
        files_list.write_text("6.9.9/gcc_64/lib/libextra\n6.9.9/gcc_64/../../outside\noutside\n", encoding="utf-8")
    uninstall_qt(str(tmp_path / "out"), "6.9.9/gcc_64", ["qtextra"])
    assert not (qt / "lib" / "libextra").exists()
    assert outside.read_bytes() == b"not Qt's"


def test_uninstall_qt_removes_a_whole_qt(monkeypatch, tmp_path):
    qt = install_qt_with_a_module(monkeypatch, tmp_path)
    os.chmod(qt / "bin" / "tool", stat.S_IREAD)
    uninstall_qt(str(tmp_path / "out"), "6.9.9/gcc_64")
    assert not qt.exists()
    # The version's folder goes with its last build
    assert not qt.parent.exists()
    assert records_of(tmp_path) == []
    # aqt removes only what it has a record of
    (tmp_path / "out" / "6.9.9" / "gcc_64").mkdir(parents=True)
    with pytest.raises(CliInputError) as error:
        uninstall_qt(str(tmp_path / "out"), "6.9.9/gcc_64")
    assert "aqt removes only what it installed itself" in str(error.value)
    assert qt.exists()


def test_uninstall_qt_that_fails_halfway_leaves_the_rest_counted_as_not_installed(monkeypatch, tmp_path):
    qt = install_qt_with_a_module(monkeypatch, tmp_path)
    out = str(tmp_path / "out")

    def in_use(path: str) -> None:
        raise file_in_use_error(path)

    monkeypatch.setattr("aqt.records._remove_file", in_use)
    with pytest.raises(DiskAccessNotPermitted) as error:
        uninstall_qt(out, "6.9.9/gcc_64", ["qtextra"])
    assert f"Failed to remove qtextra from {qt}: The file is in use by another program: '{qt}" in format(error.value)
    assert (qt / "lib" / "libextra").exists()
    assert len(records_of(tmp_path)) == 6
    assert installed_qt(out) == {"6.9.9/gcc_64": {"": True, "qtextra": False}}

    monkeypatch.setattr("aqt.records._remove_folder", in_use)
    with pytest.raises(DiskAccessNotPermitted) as error:
        uninstall_qt(out, "6.9.9/gcc_64")
    assert f"Failed to remove Qt from {qt}: The file is in use by another program: '{qt}'" in format(error.value)
    assert (qt / "bin" / "tool").exists()
    assert installed_qt(out) == {"6.9.9/gcc_64": {"": False, "qtextra": False}}


def test_uninstall_qt_of_two_modules_removes_the_second_when_the_first_fails(monkeypatch, tmp_path):
    qt = install_qt_with_a_module(monkeypatch, tmp_path)
    install_archive(monkeypatch, tmp_path, "qtother", {"6.9.9/gcc_64/lib/libother": b"other"}, module="qtother")
    out = str(tmp_path / "out")

    def in_use_for_qtextra(path: str) -> None:
        if "libextra" in path:
            raise file_in_use_error(path)
        os.remove(path)

    with monkeypatch.context() as patched:
        patched.setattr("aqt.records._remove_file", in_use_for_qtextra)
        with pytest.raises(DiskAccessNotPermitted):
            uninstall_qt(out, "6.9.9/gcc_64", ["qtextra", "qtother"])
    assert not (qt / "lib" / "libother").exists()
    assert records_of(tmp_path) == ["qtbase.files", "qtbase.json", "qtextra.files", "qtextra.json"]
    # The next run finishes what this one could not
    with only_run_in(lock_of(out)):
        clear_unfinished(out)
    assert not (qt / "lib" / "libextra").exists()
    assert records_of(tmp_path) == ["qtbase.files", "qtbase.json"]


def test_installer_tells_a_file_in_use_apart_for_the_main_process(monkeypatch):
    def in_use(*args, **kwargs) -> None:
        raise file_in_use_error("C:/Qt/6.9.9/msvc2022_64/bin/Qt6Core.dll")

    monkeypatch.setattr("aqt.installer._install_archive", in_use)
    with pytest.raises(FileInUseError) as error:
        installer()
    # As it reaches the main process from a worker, without Windows' own error code
    crossed = pickle.loads(pickle.dumps(error.value))
    assert type(crossed) is FileInUseError and getattr(crossed, "winerror", None) is None
    message = format(DiskAccessNotPermitted.naming_the_file("Failed to write", crossed))
    assert "The file is in use by another program: 'C:/Qt/6.9.9/msvc2022_64/bin/Qt6Core.dll'" in message

    def denied(*args, **kwargs) -> None:
        raise PermissionError(errno.EACCES, "Permission denied", "/opt/qt")

    monkeypatch.setattr("aqt.installer._install_archive", denied)
    with pytest.raises(PermissionError) as error:
        installer()
    assert type(error.value) is PermissionError


def test_run_installer_dry_run_lists_only_what_is_not_installed(monkeypatch, tmp_path, capsys):
    installed = make_one_file_archive(tmp_path)
    install_one_file_archive(monkeypatch, tmp_path, installed)
    missing = QtPackage(
        "qtextra", "base_url", "online/qtsdkrepository/extra.7z", "extra.7z", "", "package_desc", "pkg_update_name"
    )
    Cli()._setup_settings()
    run_installer([installed, missing], str(tmp_path / "out"), None, False, tmp_path, dry_run=True)
    err = capsys.readouterr().err
    listed = err[err.index("DRY RUN") :]
    assert "  - qtextra: online/qtsdkrepository/extra.7z" in listed
    assert "archive.7z" not in listed
    assert "Total packages: 1\n" in err
    assert "Already installed, so not listed: 1\n" in err


def test_run_installer_starts_no_workers_when_everything_is_installed(monkeypatch, tmp_path, capsys):
    qt_package = make_one_file_archive(tmp_path)
    install_one_file_archive(monkeypatch, tmp_path, qt_package)

    def no_workers(*args):
        assert False, "Nothing is left to install, so no worker is needed"

    monkeypatch.setattr("aqt.installer.Workers", no_workers)
    Cli()._setup_settings()
    run_installer([qt_package], str(tmp_path / "out"), None, False, tmp_path)
    assert capsys.readouterr().err.endswith("INFO    : Already installed: archive.7z\n")


def test_cli_lists_and_uninstalls(monkeypatch, tmp_path, capsys):
    qt = install_qt_with_a_module(monkeypatch, tmp_path)
    out = str(tmp_path / "out")
    cli = Cli()
    cli._setup_settings()
    assert cli.run(["list-installed", "--outputdir", out]) == 0
    assert capsys.readouterr().out == "6.9.9/gcc_64 qtextra\n"
    assert cli.run(["uninstall-qt", "linux", "desktop", "6.9.9", "gcc_64", "--outputdir", out, "-m", "qtextra"]) == 0
    assert not (qt / "lib" / "libextra").exists()
    capsys.readouterr()
    assert cli.run(["list-installed", "--outputdir", out]) == 0
    assert capsys.readouterr().out == "6.9.9/gcc_64\n"
    assert cli.run(["uninstall-qt", "linux", "desktop", "6.9.9", "gcc_64", "--outputdir", out]) == 0
    assert not qt.exists()
    capsys.readouterr()
    assert cli.run(["list-installed", "--outputdir", out]) == 0
    assert capsys.readouterr().out == ""


def test_cli_uninstalls_by_the_folder_it_lists(monkeypatch, tmp_path, capsys):
    qt = install_qt_with_a_module(monkeypatch, tmp_path)
    out = str(tmp_path / "out")
    cli = Cli()
    cli._setup_settings()
    assert cli.run(["list-installed", "--outputdir", out]) == 0
    assert capsys.readouterr().out == "6.9.9/gcc_64 qtextra\n"
    # The folder that list-installed prints takes the place of the host and the architecture
    assert cli.run(["uninstall-qt", "gcc_64", "desktop", "6.9.9", "--outputdir", out, "-m", "qtextra"]) == 0
    assert not (qt / "lib" / "libextra").exists()
    assert (qt / "bin" / "tool").exists()
    assert cli.run(["uninstall-qt", "gcc_64", "desktop", "6.9.9", "--outputdir", out]) == 0
    assert not qt.exists()
    capsys.readouterr()
    assert cli.run(["list-installed", "--outputdir", out]) == 0
    assert capsys.readouterr().out == ""


def test_cli_lists_no_build_whose_qt_itself_has_no_record(monkeypatch, tmp_path, capsys):
    # A module alone, as --noarchives installs it, or as a run leaves it that was cut off early
    install_archive(monkeypatch, tmp_path, "qtextra", {"6.9.9/gcc_64/lib/libextra": b"extra"}, module="qtextra")
    cli = Cli()
    cli._setup_settings()
    capsys.readouterr()
    assert cli.run(["list-installed", "--outputdir", str(tmp_path / "out")]) == 0
    out, err = capsys.readouterr()
    assert out == ""
    assert "aqt has no record of Qt itself there, only of qtextra" in err
    # Qt itself with one of its two archives is not listed either
    install_archive(monkeypatch, tmp_path, "qtbase", {"6.9.9/gcc_64/bin/tool": b"a tool"}, archives_of_package=2)
    assert cli.run(["list-installed", "--outputdir", str(tmp_path / "out")]) == 0
    out, err = capsys.readouterr()
    assert out == ""
    assert "not installed in full: Qt itself" in err


def test_uninstall_qt_leaves_a_qt_that_is_a_link(monkeypatch, tmp_path):
    if sys.platform == "win32":
        pytest.skip("Making a link needs a right that a Windows user may lack")
    qt = install_qt_with_a_module(monkeypatch, tmp_path)
    real = tmp_path / "real"
    qt.rename(real)
    qt.symlink_to(real)
    mode = real.stat().st_mode
    with pytest.raises(CliInputError):
        uninstall_qt(str(tmp_path / "out"), "6.9.9/gcc_64")
    assert (real / "bin" / "tool").read_bytes() == b"a tool"
    assert real.stat().st_mode == mode
    assert len(records_of(tmp_path)) == 6


def test_uninstall_qt_refuses_when_a_staying_archive_has_no_list(monkeypatch, tmp_path):
    qt = install_qt_with_a_module(monkeypatch, tmp_path)
    for files_list in (tmp_path / "out" / ".aqtinstall").glob("qtbase.7z.*.files"):
        files_list.unlink()
    with pytest.raises(CliInputError):
        uninstall_qt(str(tmp_path / "out"), "6.9.9/gcc_64", ["qtextra"])
    assert (qt / "lib" / "shared").read_bytes() == b"shared"
    assert (qt / "lib" / "libextra").exists()


def test_uninstall_qt_removes_no_file_behind_a_link_that_leads_out_of_the_qt(monkeypatch, tmp_path):
    if sys.platform == "win32":
        pytest.skip("Making a link needs a right that a Windows user may lack")
    qt = install_qt_with_a_module(monkeypatch, tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "victim").write_bytes(b"not Qt's")
    (qt / "lib" / "ext").symlink_to(elsewhere)
    for files_list in (tmp_path / "out" / ".aqtinstall").glob("qtextra.7z.*.files"):
        files_list.write_text("6.9.9/gcc_64/lib/libextra\n6.9.9/gcc_64/lib/ext/victim\n", encoding="utf-8")
    uninstall_qt(str(tmp_path / "out"), "6.9.9/gcc_64", ["qtextra"])
    assert not (qt / "lib" / "libextra").exists()
    assert (elsewhere / "victim").read_bytes() == b"not Qt's"


def test_uninstall_qt_removes_no_module_of_a_qt_that_is_a_link(monkeypatch, tmp_path):
    if sys.platform == "win32":
        pytest.skip("Making a link needs a right that a Windows user may lack")
    qt = install_qt_with_a_module(monkeypatch, tmp_path)
    real = tmp_path / "real"
    qt.rename(real)
    qt.symlink_to(real)
    with pytest.raises(CliInputError):
        uninstall_qt(str(tmp_path / "out"), "6.9.9/gcc_64", ["qtextra"])
    assert (real / "lib" / "libextra").read_bytes() == b"extra"
    assert len(records_of(tmp_path)) == 6


def test_install_installs_again_an_archive_whose_record_has_no_list_of_files(monkeypatch, tmp_path):
    install_archive(monkeypatch, tmp_path, "qtbase", {"6.9.9/gcc_64/bin/tool": b"a tool"})
    for files_list in (tmp_path / "out" / ".aqtinstall").glob("*.files"):
        files_list.unlink()
    tool = tmp_path / "out" / "6.9.9" / "gcc_64" / "bin" / "tool"
    tool.write_bytes(b"changed")
    install_archive(monkeypatch, tmp_path, "qtbase", {"6.9.9/gcc_64/bin/tool": b"a tool"})
    assert tool.read_bytes() == b"a tool"
    assert records_of(tmp_path) == ["qtbase.files", "qtbase.json"]


@contextmanager
def stopped_at(monkeypatch, target: str, call: int, *, after: bool = False):
    """Stops the run, as Ctrl+C does, at the given call of the function named, or right after it"""
    real = resolve_name(target)
    calls: List[int] = []

    def stop(*args, **kwargs):
        calls.append(1)
        if len(calls) == call and not after:
            raise KeyboardInterrupt
        done = real(*args, **kwargs)
        if len(calls) == call:
            raise KeyboardInterrupt
        return done

    with monkeypatch.context() as patched, pytest.raises(KeyboardInterrupt):
        patched.setattr(target, stop)
        yield


def files_of(folder: Path) -> Dict[str, bytes]:
    return {str(path.relative_to(folder)): path.read_bytes() for path in folder.rglob("*") if path.is_file()}


def clear_away(folder: Path) -> None:
    out = str(folder / "out")
    with only_run_in(lock_of(out)):
        clear_unfinished(out)


EXTRA = {
    "6.9.9/gcc_64/lib/libextra": b"extra",
    "6.9.9/gcc_64/lib/shared": b"shared",
    "6.9.9/gcc_64/qml/Extra/qmldir": b"module Extra",
}


def test_what_a_stopped_install_left_is_cleared_away(monkeypatch, tmp_path):
    out = tmp_path / "out"
    install_archive(
        monkeypatch, tmp_path, "qtbase", {"6.9.9/gcc_64/bin/tool": b"a tool", "6.9.9/gcc_64/lib/shared": b"shared"}
    )
    clear_away(tmp_path)
    before = files_of(out)
    # Stopped with all files unpacked, but before the record says so
    with stopped_at(monkeypatch, "aqt.records.Record.finish", 1):
        install_archive(monkeypatch, tmp_path, "qtextra", EXTRA, module="qtextra")
    assert (out / "6.9.9" / "gcc_64" / "lib" / "libextra").exists()
    assert installed_qt(str(out)) == {"6.9.9/gcc_64": {"": True, "qtextra": False}}
    # A kill leaves the archives it had downloaded too
    (out / ".aqtinstall" / "tmpabc.part").mkdir()
    (out / ".aqtinstall" / "tmpabc.part" / "qtextra.7z").write_bytes(b"an archive")
    # Another run may be at work there, unless this one has the folder's lock
    clear_unfinished(str(out))
    assert (out / "6.9.9" / "gcc_64" / "lib" / "libextra").exists()
    clear_away(tmp_path)
    assert files_of(out) == before
    assert not (out / "6.9.9" / "gcc_64" / "qml").exists()
    assert installed_qt(str(out)) == {"6.9.9/gcc_64": {"": True}}


def test_a_stopped_install_that_runs_again_ends_as_one_that_was_not_stopped(monkeypatch, tmp_path):
    for folder in (tmp_path / "once", tmp_path / "twice"):
        folder.mkdir()
        if folder.name == "twice":
            with stopped_at(monkeypatch, "aqt.records.Record.finish", 1):
                install_archive(monkeypatch, folder, "qtextra", EXTRA, module="qtextra")
        install_archive(monkeypatch, folder, "qtextra", EXTRA, module="qtextra")
    assert files_of(tmp_path / "twice" / "out") == files_of(tmp_path / "once" / "out")


def test_what_is_in_the_way_of_an_archive_goes(monkeypatch, tmp_path):
    # What an aqt from before the records left, which no later run got past
    lib = tmp_path / "out" / "6.9.9" / "gcc_64" / "lib"
    lib.mkdir(parents=True)
    (lib / "shared").write_bytes(b"half")
    os.chmod(lib / "shared", stat.S_IREAD)
    if sys.platform != "win32":
        (lib / "libextra").symlink_to("nowhere")
    install_archive(monkeypatch, tmp_path, "qtextra", EXTRA, module="qtextra")
    assert (lib / "shared").read_bytes() == b"shared"
    assert (lib / "libextra").read_bytes() == b"extra" and not (lib / "libextra").is_symlink()


def test_a_stopped_removal_goes_on_with_the_next_run(monkeypatch, tmp_path):
    qt = install_qt_with_a_module(monkeypatch, tmp_path)
    with stopped_at(monkeypatch, "aqt.records._remove_file", 1, after=True):
        uninstall_qt(str(tmp_path / "out"), "6.9.9/gcc_64", ["qtextra"])
    assert len(records_of(tmp_path)) == 6
    clear_away(tmp_path)
    assert records_of(tmp_path) == ["qtbase.files", "qtbase.json"]
    assert not (qt / "lib" / "libextra").exists() and not (qt / "qml").exists()
    assert (qt / "lib" / "shared").exists()
    # And so does the removal of a whole Qt, whatever is on no archive's list
    (qt / "bin" / "qt.conf").write_text("[Paths]")
    with stopped_at(monkeypatch, "aqt.records._remove_folder", 1):
        uninstall_qt(str(tmp_path / "out"), "6.9.9/gcc_64")
    assert qt.exists()
    clear_away(tmp_path)
    assert not qt.parent.exists()
    assert records_of(tmp_path) == []


def test_uninstall_qt_takes_parts_of_qt_itself_and_with_the_last_the_whole_qt(monkeypatch, tmp_path, capsys):
    qt = tmp_path / "out" / "6.9.9" / "gcc_64"
    out = str(tmp_path / "out")
    parts = {"qtbase": "bin/tool", "qtsvg": "lib/libsvg", "qtdoc": "doc/index"}
    for name, file in parts.items():
        install_archive(monkeypatch, tmp_path, f"{name}-Linux", {f"6.9.9/gcc_64/{file}": b"a file"}, archives_of_package=3)
    install_archive(monkeypatch, tmp_path, "qtextra", EXTRA, module="qtextra")
    (qt / "bin" / "qt.conf").write_text("[Paths]")
    uninstall_qt(out, "6.9.9/gcc_64", ["qtsvg"])
    assert not (qt / "lib" / "libsvg").exists()
    # What is left counts as whole, for list-installed as for install-qt
    assert installed_qt(out) == {"6.9.9/gcc_64": {"": True, "qtextra": True}}
    uninstall_qt(out, "6.9.9/gcc_64", ["qtbase", "qtdoc"])
    assert not qt.parent.exists()
    assert records_of(tmp_path) == []


def test_uninstall_qt_leaves_a_qt_that_did_not_come_from_aqt(monkeypatch, tmp_path):
    qt = tmp_path / "out" / "6.9.9" / "gcc_64"
    (qt / "mkspecs").mkdir(parents=True)
    (qt / "mkspecs" / "qconfig.pri").write_bytes(b"from Qt's own installer")
    install_archive(monkeypatch, tmp_path, "qtsvg-Linux", {"6.9.9/gcc_64/lib/libsvg": b"svg"})
    uninstall_qt(str(tmp_path / "out"), "6.9.9/gcc_64", ["qtsvg"])
    assert not (qt / "lib").exists()
    assert (qt / "mkspecs" / "qconfig.pri").exists()


def test_install_brings_back_only_the_archive_that_misses_a_file(monkeypatch, tmp_path):
    out = tmp_path / "out"
    qt = install_qt_with_a_module(monkeypatch, tmp_path)
    packages = [
        QtPackage(name, "base_url", f"online/qtsdkrepository/{name}.7z", f"{name}.7z", "", "", "", module=module)
        for name, module in (("qtbase", ""), ("qtextra", "qtextra"), ("qtextra-qml", "qtextra"))
    ]
    downloaded: List[str] = []

    def mock_download(url, archive, *args):
        downloaded.append(archive.name)
        shutil.copy(tmp_path / "made" / archive.name, archive)

    monkeypatch.setattr("aqt.installer.downloadBinaryFile", mock_download)
    run_installer(packages, str(out), None, False, tmp_path)
    assert downloaded == []
    (qt / "qml" / "Extra" / "deep" / "qmldir").unlink()
    run_installer(packages, str(out), None, False, tmp_path)
    assert downloaded == ["qtextra-qml.7z"]
    assert (qt / "qml" / "Extra" / "deep" / "qmldir").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="Making a link needs a right that a Windows user may lack")
def test_a_link_that_leads_nowhere_is_there(monkeypatch, tmp_path):
    install_archive(monkeypatch, tmp_path, "qtbase", {"6.9.9/gcc_64/lib/libtool": b"a tool"})
    library = tmp_path / "out" / "6.9.9" / "gcc_64" / "lib" / "libtool"
    library.unlink()
    library.symlink_to("nowhere")
    assert installed_qt(str(tmp_path / "out")) == {"6.9.9/gcc_64": {"": True}}


def install_docs(monkeypatch, folder: Path) -> Path:
    """Installs a Qt and the documentation of three modules, and returns the Qt's qt.conf"""
    install_archive(monkeypatch, folder, "qtbase", {"6.9.9/gcc_64/bin/tool": b"a tool"})
    for name, module in (("qtcore", ""), ("qtgui", ""), ("qtcharts", "qtcharts")):
        install_archive(
            monkeypatch,
            folder,
            f"{name}-documentation",
            {f"{name}/{name}.html": b"<p>", f"{name}.qch": b"help"},
            into="Docs/Qt-6.9.9",
            qt_folder="",
            module=module,
        )
    conf = folder / "out" / "6.9.9" / "gcc_64" / "bin" / "qt.conf"
    conf.write_text("[Paths]\nPrefix=..\nDocumentation=../../Docs/Qt-6.9.9\n", "UTF-8")
    return conf


def test_cli_uninstalls_documentation(monkeypatch, tmp_path, capsys):
    conf = install_docs(monkeypatch, tmp_path)
    docs, out = tmp_path / "out" / "Docs", str(tmp_path / "out")
    cli = Cli()
    assert cli.run(["uninstall-doc", "6.9.9", "-O", out, "-m", "qtcore", "qtcharts", "qtnone"]) == 0
    assert "qtnone is not recorded as installed" in capsys.readouterr().err
    assert sorted(files_of(docs / "Qt-6.9.9")) == sorted([str(Path("qtgui", "qtgui.html")), "qtgui.qch"])
    assert "Docs" in conf.read_text("UTF-8")
    assert cli.run(["uninstall-doc", "6.9.8", "-O", out]) == 1
    assert cli.run(["uninstall-doc", "6.9.9", "-O", out]) == 0
    assert not docs.exists()
    # Without documentation, the Qt points at its own folder again
    assert conf.read_text("UTF-8") == "[Paths]\nPrefix=..\n"
    assert cli.run(["list-installed", "-O", out]) == 0
    assert capsys.readouterr().out == "6.9.9/gcc_64\n"
    assert cli.run(["uninstall-doc", "6.9.9", "-O", out]) == 1


def test_the_run_that_ends_a_stopped_removal_of_documentation_mends_qt_conf(monkeypatch, tmp_path):
    conf = install_docs(monkeypatch, tmp_path)
    with stopped_at(monkeypatch, "aqt.records._remove_file", 1):
        uninstall_docs(str(tmp_path / "out"), "6.9.9")
    # Any run that changes something there does, such as one that removes a module that is not there
    assert Cli().run(["uninstall-qt", "gcc_64", "desktop", "6.9.9", "-O", str(tmp_path / "out"), "-m", "qtnone"]) == 0
    assert not (tmp_path / "out" / "Docs").exists()
    assert conf.read_text("UTF-8") == "[Paths]\nPrefix=..\n"


def test_uninstalling_where_nothing_was_installed_leaves_nothing_behind(tmp_path):
    assert Cli().run(["uninstall-qt", "gcc_64", "desktop", "6.9.9", "-O", str(tmp_path)]) == 1
    assert Cli().run(["uninstall-doc", "6.9.9", "-O", str(tmp_path)]) == 1
    assert Cli().run(["list-installed", "-O", str(tmp_path)]) == 0
    assert list(tmp_path.iterdir()) == []


def cli_that_installs_qtbase(monkeypatch) -> List[str]:
    """Readies a mocked Qt 6.1.0 on the server, and returns the command that installs it"""
    archive = plain_qt6base_archive("qt.qt6.610.win64_mingw81", "win64_mingw81")
    archive.version, archive.arch_dir = "6.1.0", "mingw81_64"
    mock_get_url, mock_download_archive = make_mock_geturl_download_archive(
        standard_archives=[archive], standard_updates_url="windows_x86/desktop/qt6_610/Updates.xml"
    )
    monkeypatch.setattr("aqt.archives.getUrl", mock_get_url)
    monkeypatch.setattr("aqt.helper.getUrl", mock_get_url)
    monkeypatch.setattr("aqt.installer.downloadBinaryFile", mock_download_archive)
    Settings.load_settings()
    return "install-qt windows desktop 6.1.0 win64_mingw81".split()


@pytest.mark.parametrize("stopped", ("aqt.installer._is_7zfile", "aqt.records.Record.finish", "aqt.updater.replace_file"))
def test_cli_stopped_by_ctrl_c_clears_away_what_it_left(monkeypatch, tmp_path, capsys, stopped):
    command = cli_that_installs_qtbase(monkeypatch)
    out, archives = tmp_path / "out", tmp_path / "archives"
    archives.mkdir()
    unfinished = archives / "qtother.7z.1.aqt.part"
    unfinished.write_bytes(b"half")
    command += ["-O", str(out), "-d", str(archives)]

    def stop(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patched:
        patched.setattr(stopped, stop)
        assert Cli().run(command) == 1
    assert "keyboard interrupt" in capsys.readouterr().err
    assert not unfinished.exists()
    assert not list((out / ".aqtinstall").glob("*.part"))
    if "updater" not in stopped:
        assert [path.name for path in out.iterdir()] == [".aqtinstall"]
        assert [path.name for path in (out / ".aqtinstall").iterdir()] == ["lock"]
    # The same command then ends as if it had never been stopped
    clean = tmp_path / "clean"
    assert Cli().run(command) == 0
    assert Cli().run([*command[:5], "-O", str(clean)]) == 0
    assert files_of(out / "6.1.0") == {
        file: content.replace(str(clean).encode(), str(out).encode()) for file, content in files_of(clean / "6.1.0").items()
    }


def test_the_program_clears_away_undisturbed_by_a_second_ctrl_c(monkeypatch, tmp_path, capsys):
    command = [*cli_that_installs_qtbase(monkeypatch), "-O", str(tmp_path / "out")]
    monkeypatch.setattr("sys.argv", ["aqt", *command])
    pressed: List[int] = []

    def press_and(real: Callable):
        def pressed_first(*args):
            pressed.append(1)
            signal.raise_signal(signal.SIGINT)
            return real(*args)

        return pressed_first

    monkeypatch.setattr("aqt.records.Record.finish", press_and(resolve_name("aqt.records.Record.finish")))
    monkeypatch.setattr("aqt.records._clear_away", press_and(resolve_name("aqt.records._clear_away")))
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        assert aqt.main() == 1
    finally:
        signal.signal(signal.SIGINT, before)
    assert len(pressed) == 2
    assert "keyboard interrupt" in capsys.readouterr().err
    assert [path.name for path in (tmp_path / "out").rglob("*")] == [".aqtinstall", "lock"]


def test_cli_dry_run_takes_no_lock(monkeypatch, tmp_path):
    command = cli_that_installs_qtbase(monkeypatch)
    assert Cli().run([*command, "-O", str(tmp_path / "out"), "--dry-run"]) == 0
    assert not (tmp_path / "out").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="Windows does not refuse files in a read-only folder")
def test_cli_takes_archives_from_a_folder_it_cannot_write_to(monkeypatch, tmp_path):
    if os.geteuid() == 0:
        pytest.skip("Nothing is refused to root")
    command = [*cli_that_installs_qtbase(monkeypatch), "--keep", "-d", str(tmp_path / "archives")]
    assert Cli().run([*command, "-O", str(tmp_path / "first")]) == 0
    archive = next((tmp_path / "archives").glob("*.7z"))
    digest = hashlib.sha256(archive.read_bytes()).digest()
    monkeypatch.setattr("aqt.installer.get_hash", lambda *args, **kwargs: digest)
    (tmp_path / "archives" / ".aqt.lock").unlink()
    os.chmod(tmp_path / "archives", 0o555)
    try:
        assert Cli().run([*command, "-O", str(tmp_path / "second")]) == 0
    finally:
        os.chmod(tmp_path / "archives", 0o755)
    assert files_of(tmp_path / "second" / "6.1.0")


@pytest.mark.skipif(sys.platform == "win32", reason="Windows does not refuse files in a read-only folder")
def test_cli_goes_on_in_a_read_only_folder_that_holds_everything(monkeypatch, tmp_path, capsys):
    if os.geteuid() == 0:
        pytest.skip("Nothing is refused to root")
    out = tmp_path / "out"
    command = [*cli_that_installs_qtbase(monkeypatch), "-O", str(out)]
    assert Cli().run(command) == 0
    before = files_of(out)
    folders = [out, *(path for path in out.rglob("*") if path.is_dir())]
    for folder in folders:
        os.chmod(folder, 0o555)
    try:
        capsys.readouterr()
        assert Cli().run(command) == 0
        assert "Already installed: qtbase" in capsys.readouterr().err
        assert Cli().run([*command, "-m", "qtnone"]) == 1
    finally:
        for folder in folders:
            os.chmod(folder, 0o755)
    assert files_of(out) == before


def in_use(path: str, *args, **kwargs):
    raise PermissionError(errno.EACCES, "Permission denied", path)


def test_what_is_installed_after_a_failed_removal_of_the_whole_qt_stays(monkeypatch, tmp_path):
    out = tmp_path / "out"
    qt = install_qt_with_a_module(monkeypatch, tmp_path)
    with monkeypatch.context() as patched, pytest.raises(DiskAccessNotPermitted):
        patched.setattr("aqt.records._remove_folder", in_use)
        uninstall_qt(str(out), "6.9.9/gcc_64")
    qtbase = QtPackage(
        "qtbase", "base_url", "online/qtsdkrepository/qtbase.7z", "qtbase.7z", "", "", "", qt_folder="6.9.9/gcc_64"
    )
    qtbase.archives_of_package = 1
    monkeypatch.setattr(
        "aqt.installer.downloadBinaryFile",
        lambda url, archive, *args: shutil.copy(tmp_path / "made" / archive.name, archive),
    )
    run_installer([qtbase], str(out), None, False, tmp_path)
    clear_away(tmp_path)
    # The module goes, as was asked, and the Qt that was installed again stays, with what they share
    assert installed_qt(str(out)) == {"6.9.9/gcc_64": {"": True}}
    assert (qt / "lib" / "shared").exists() and not (qt / "lib" / "libextra").exists()


@pytest.mark.parametrize("arguments", (["-m", "qtextra"], []))
def test_cli_ends_a_stopped_removal_without_an_error(monkeypatch, tmp_path, arguments):
    install_qt_with_a_module(monkeypatch, tmp_path)
    command = ["uninstall-qt", "gcc_64", "desktop", "6.9.9", "-O", str(tmp_path / "out"), *arguments]
    with monkeypatch.context() as patched:
        real = resolve_name("aqt.records._remove_file" if arguments else "aqt.records._remove_folder")

        def stop(path):
            real(path)
            raise KeyboardInterrupt

        patched.setattr("aqt.records._remove_file" if arguments else "aqt.records._remove_folder", stop)
        assert Cli().run(command) == 1
    assert Cli().run(command) == 0
    assert records_of(tmp_path) == (["qtbase.files", "qtbase.json"] if arguments else [])


def test_cli_ends_a_stopped_removal_of_documentation_without_an_error(monkeypatch, tmp_path):
    conf = install_docs(monkeypatch, tmp_path)
    command = ["uninstall-doc", "6.9.9", "-O", str(tmp_path / "out")]
    # Stopped with every file gone, as the first record goes: no Qt may name the documentation any more
    with stopped_at(monkeypatch, "aqt.records.Record.forget", 1):
        uninstall_docs(str(tmp_path / "out"), "6.9.9")
    assert conf.read_text("UTF-8") == "[Paths]\nPrefix=..\n"
    assert Cli().run(command) == 0
    assert records_of(tmp_path) == ["qtbase.files", "qtbase.json"]


def test_a_part_whose_install_was_stopped_does_not_keep_another_from_going(monkeypatch, tmp_path):
    install_archive(monkeypatch, tmp_path, "qtbase-Linux", {"6.9.9/gcc_64/bin/tool": b"a tool"}, archives_of_package=2)
    with stopped_at(monkeypatch, "aqt.records._write_whole", 2):  # Before the list of its files
        install_archive(monkeypatch, tmp_path, "qtsvg-Linux", {"6.9.9/gcc_64/lib/libsvg": b"svg"}, archives_of_package=2)
    assert Cli().run(["uninstall-qt", "gcc_64", "desktop", "6.9.9", "-O", str(tmp_path / "out"), "-m", "qtbase"]) == 0
    assert records_of(tmp_path) == []


def test_run_installer_keeps_other_runs_out_by_itself(monkeypatch, tmp_path):
    held: List[bool] = []
    monkeypatch.setattr(
        "aqt.installer.installer",
        lambda *args: held.extend([holds(lock_of(str(tmp_path / "out"))), holds(tmp_path / ".aqt.lock")]),
    )
    package = QtPackage("qtbase", "base_url", "online/qtsdkrepository/qtbase.7z", "qtbase.7z", "", "", "")
    run_installer([package], str(tmp_path / "out"), None, True, tmp_path)
    assert held == [True, True]
    assert not holds(lock_of(str(tmp_path / "out")))


@pytest.mark.parametrize("error", (errno.ENOSPC, errno.EDQUOT))
def test_a_disk_too_full_for_any_file_is_named_as_such(monkeypatch, tmp_path, error):
    def full(path, *args, **kwargs):
        raise OSError(error, "No space left on device", str(path))

    monkeypatch.setattr("aqt.lock.Path.mkdir", full)
    package = QtPackage("qtbase", "base_url", "online/qtsdkrepository/qtbase.7z", "qtbase.7z", "", "", "")
    with pytest.raises(OutOfDiskSpace, match="Insufficient disk space"):
        with Cli()._folder_for_archives([package], str(tmp_path / "out"), None, False, False):
            pytest.fail("Nothing is downloaded to a full disk")


@pytest.mark.parametrize("names", (["qtextra"], ["qtsvg"], None))
def test_uninstall_qt_frees_a_full_disk(monkeypatch, tmp_path, names):
    out = str(tmp_path / "out")
    for name in ("qtbase", "qtsvg"):
        install_archive(
            monkeypatch, tmp_path, f"{name}-Linux", {f"6.9.9/gcc_64/lib/{name}": b"a file"}, archives_of_package=2
        )
    install_archive(monkeypatch, tmp_path, "qtextra", EXTRA, module="qtextra")
    removed: List[str] = []
    write, remove_file, remove_folder = (
        resolve_name(f"aqt.records.{name}") for name in ("_write_whole", "_remove_file", "_remove_folder")
    )

    def write_when_there_is_room(file, text):
        if not removed:
            raise OSError(errno.ENOSPC, "No space left on device", str(file))
        write(file, text)

    monkeypatch.setattr("aqt.records._write_whole", write_when_there_is_room)
    monkeypatch.setattr("aqt.records._remove_file", lambda path: (removed.append(path), remove_file(path)))
    monkeypatch.setattr("aqt.records._remove_folder", lambda path: (removed.append(path), remove_folder(path)))
    uninstall_qt(out, "6.9.9/gcc_64", names)
    parts = {"": True, "qtextra": True}
    if names == ["qtextra"]:
        del parts["qtextra"]
    assert installed_qt(out) == ({"6.9.9/gcc_64": parts} if names else {})
    assert not (
        tmp_path / "out" / "6.9.9" / "gcc_64" / "lib" / (names or ["qtbase"])[0].replace("qtextra", "libextra")
    ).exists()


def test_a_qt_that_was_cut_off_does_not_count_as_whole_without_a_part(monkeypatch, tmp_path):
    out = str(tmp_path / "out")

    def install(name: str) -> None:
        install_archive(
            monkeypatch, tmp_path, f"{name}-Linux", {f"6.9.9/gcc_64/lib/{name}": b"a file"}, archives_of_package=4
        )

    def is_whole() -> bool:
        return installed_qt(out)["6.9.9/gcc_64"][""]

    for name in ("qtbase", "qtsvg", "qttools"):
        install(name)
    uninstall_qt(out, "6.9.9/gcc_64", ["qtsvg"])
    assert not is_whole()
    install("qtdoc")
    assert is_whole()
    # A part that comes back and goes again is counted once
    install("qtsvg")
    assert is_whole()
    uninstall_qt(out, "6.9.9/gcc_64", ["qtsvg"])
    uninstall_qt(out, "6.9.9/gcc_64", ["qtdoc"])
    assert is_whole()


@pytest.mark.skipif(sys.platform == "win32", reason="Making a link needs a right that a Windows user may lack")
def test_uninstall_docs_says_when_the_documentation_lies_behind_a_link(monkeypatch, tmp_path):
    install_docs(monkeypatch, tmp_path)
    docs = tmp_path / "out" / "Docs"
    docs.rename(tmp_path / "elsewhere")
    docs.symlink_to(tmp_path / "elsewhere")
    with pytest.raises(CliInputError) as error:
        uninstall_docs(str(tmp_path / "out"), "6.9.9")
    assert "lies behind a link" in str(error.value)
    assert (tmp_path / "elsewhere" / "Qt-6.9.9" / "qtgui.qch").exists()
    assert len(records_of(tmp_path)) == 8


def test_the_root_of_a_drive_holds_its_files():
    root = os.path.abspath(os.sep)
    assert aqt.records._Within(root).holds(os.path.join(root, "a file"))


@pytest.mark.skipif(sys.platform == "win32", reason="The stand-in for 7z is a shell script")
def test_an_outside_7z_that_fails_leaves_no_archive_marked_installed(monkeypatch, tmp_path):
    out = tmp_path / "out"
    package = install_archive(monkeypatch, tmp_path, "qtextra", EXTRA, module="qtextra")
    (out / "6.9.9" / "gcc_64" / "lib" / "libextra").unlink()
    sevenzip = tmp_path / "7z"
    sevenzip.write_text(f"#!/bin/sh\necho half > {out}/6.9.9/gcc_64/lib/libextra\nexit $(cat {tmp_path}/code)\n")
    sevenzip.chmod(0o755)
    (tmp_path / "code").write_text("2")
    with pytest.raises(ArchiveExtractionError):
        run_installer([package], str(out), str(sevenzip), False, tmp_path)
    assert installed_qt(str(out)) == {"6.9.9/gcc_64": {"qtextra": False}}
    (tmp_path / "code").write_text("0")
    run_installer([package], str(out), str(sevenzip), False, tmp_path)
    assert installed_qt(str(out)) == {"6.9.9/gcc_64": {"qtextra": True}}


@pytest.mark.parametrize("odd", (None, "many", [], {}, float("inf")))
def test_a_record_with_an_odd_number_stops_nothing(monkeypatch, tmp_path, odd):
    install_archive(monkeypatch, tmp_path, "qtbase", {"6.9.9/gcc_64/bin/tool": b"a tool"})
    record = next((tmp_path / "out" / ".aqtinstall").glob("*.json"))
    record.write_text(json.dumps({**json.loads(record.read_text()), "archives_of_package": odd, "taken_out": odd}))
    assert Cli().run(["list-installed", "-O", str(tmp_path / "out")]) == 0


def test_a_name_with_an_odd_line_end_is_one_file(monkeypatch, tmp_path):
    install_archive(monkeypatch, tmp_path, "qtbase", {"6.9.9/gcc_64/lib/a\u2028b\x85c": b"a file"})
    assert installed_qt(str(tmp_path / "out")) == {"6.9.9/gcc_64": {"": True}}
