import hashlib
import logging
import os
import sys
import threading
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

import py7zr
import pytest

from aqt.archives import QtCreatorArchives
from aqt.exceptions import (
    ArchiveConnectionError,
    ArchiveDownloadError,
    ArchiveListError,
    CliInputError,
)
from aqt.helper import Settings
from aqt.installer import Cli
from aqt.metadata import Version


class _MockMultiprocessingContext:
    def __init__(self, *args):
        pass

    class Pool:
        def __init__(self, *args):
            pass

        def starmap(self, func: Callable, func_args: List[Tuple], *args):
            for set_of_args in func_args:
                func(*set_of_args)

        def close(self):
            pass

        def join(self):
            pass

        def terminate(self):
            pass


class _MockMultiprocessingManager:
    def dict(self):
        return {}

    def Condition(self):
        return threading.Condition()

    class Queue:
        def __init__(self, *args):
            pass

        def put_nowait(self, log_record: Optional[logging.LogRecord]):
            if not log_record or log_record.levelno < logging.INFO:
                return
            print(log_record.message, file=sys.stderr)

        def get(self, *args):
            return None


@pytest.fixture(autouse=True)
def setup():
    Settings.load_settings(os.path.join(os.path.dirname(__file__), "data", "settings.ini"))


def _listing_html(*filenames: str) -> str:
    links = "\n".join(f'<a href="{name}">{name}</a>' for name in filenames)
    return f"<html><body>{links}</body></html>"


@pytest.mark.parametrize(
    "os_name, platform_dir, files, expected_archives",
    [
        ("mac", "mac_x64", ("qtcreator.7z", "qtcreator-signed.7z", "qtcreator_dev.7z"), ["qtcreator-signed.7z"]),
        ("mac", "mac_x64", ("qtcreator.7z", "qtcreator_dev.7z"), ["qtcreator.7z"]),
        ("linux", "linux_x64", ("qtcreator.7z", "qtcreator_dev.7z"), ["qtcreator.7z"]),
        ("linux_arm64", "linux_arm64", ("qtcreator.7z",), ["qtcreator.7z"]),
        (
            "windows",
            "windows_x64",
            ("qtcreator.7z", "qtcreatorcdbext.7z", "wininterrupt.7z", "qtcreator_dev.7z"),
            ["qtcreator.7z", "qtcreatorcdbext.7z", "wininterrupt.7z"],
        ),
        (
            "windows_arm64",
            "windows_arm64",
            ("qtcreator.7z", "wininterrupt.7z"),
            ["qtcreator.7z", "wininterrupt.7z"],
        ),
    ],
)
def test_qtcreator_archives_official_releases(monkeypatch, os_name, platform_dir, files, expected_archives):
    expected_url = f"https://example.com/official_releases/qtcreator/21.0/21.0.0/installer_source/{platform_dir}/"

    def mock_get_url(url, timeout):
        assert url == expected_url
        return _listing_html(*files)

    monkeypatch.setattr("aqt.archives.getUrl", mock_get_url)

    archives = QtCreatorArchives(os_name, "21.0.0", "https://example.com")
    packages = archives.get_packages()
    assert [pkg.archive for pkg in packages] == expected_archives
    assert all(pkg.archive_install_path == "" for pkg in packages)
    assert all(
        pkg.archive_path == f"official_releases/qtcreator/21.0/21.0.0/installer_source/{platform_dir}/{pkg.archive}"
        for pkg in packages
    )


def test_qtcreator_archives_fallback_to_archive(monkeypatch):
    seen = []

    def mock_get_url(url, timeout):
        seen.append(url)
        if "/official_releases/qtcreator/" in url:
            raise ArchiveDownloadError("404 Not Found")
        return _listing_html("qtcreator-signed.7z", "qtcreator.7z")

    monkeypatch.setattr("aqt.archives.getUrl", mock_get_url)

    packages = QtCreatorArchives("mac", "14.0.2", "https://example.com").get_packages()
    assert seen == [
        "https://example.com/official_releases/qtcreator/14.0/14.0.2/installer_source/mac_x64/",
        "https://example.com/archive/qtcreator/14.0/14.0.2/installer_source/mac_x64/",
    ]
    assert [pkg.archive for pkg in packages] == ["qtcreator-signed.7z"]
    assert packages[0].archive_path == "archive/qtcreator/14.0/14.0.2/installer_source/mac_x64/qtcreator-signed.7z"
    assert packages[0].archive_install_path == ""


def test_qtcreator_archives_missing_everywhere(monkeypatch):
    monkeypatch.setattr(
        "aqt.archives.getUrl",
        lambda url, timeout: (_ for _ in ()).throw(ArchiveDownloadError("404 Not Found")),
    )
    with pytest.raises(ArchiveListError, match="Failed to locate Qt Creator 99.0.0"):
        QtCreatorArchives("mac", "99.0.0", "https://example.com")


def test_qtcreator_archives_missing_main_archive(monkeypatch):
    monkeypatch.setattr(
        "aqt.archives.getUrl",
        lambda url, timeout: _listing_html("qtcreatorcdbext.7z", "wininterrupt.7z"),
    )
    with pytest.raises(ArchiveListError, match="no prebuilt Qt Creator archive for windows_arm64"):
        QtCreatorArchives("windows_arm64", "14.0.2", "https://example.com")


def test_qtcreator_archives_propagates_connection_error(monkeypatch):
    monkeypatch.setattr(
        "aqt.archives.getUrl",
        lambda url, timeout: (_ for _ in ()).throw(ArchiveConnectionError("timeout")),
    )
    with pytest.raises(ArchiveConnectionError):
        QtCreatorArchives("linux", "21.0.0", "https://example.com")


def test_qtcreator_archives_invalid_host():
    with pytest.raises(CliInputError, match="Unsupported host"):
        QtCreatorArchives("solaris", "21.0.0", "https://example.com")


def test_qtcreator_list_versions(monkeypatch):
    pages = {
        "https://example.com/official_releases/qtcreator/": _listing_html("../", "21.0/", "20.0/", "latest/"),
        "https://example.com/official_releases/qtcreator/21.0/": _listing_html("../", "21.0.0/", "21.0.1/", "21.0.0-rc1/"),
        "https://example.com/official_releases/qtcreator/20.0/": _listing_html("../", "20.0.0/", "20.0.2/"),
        "https://example.com/archive/qtcreator/": _listing_html("../", "14.0/"),
        "https://example.com/archive/qtcreator/14.0/": _listing_html("../", "14.0.2/"),
    }

    monkeypatch.setattr("aqt.archives.getUrl", lambda url, timeout: pages[url])

    assert QtCreatorArchives.list_versions("https://example.com") == [
        Version("20.0.0"),
        Version("20.0.2"),
        Version("21.0.0"),
        Version("21.0.1"),
    ]
    assert QtCreatorArchives.list_versions("https://example.com", include_archive=True) == [
        Version("14.0.2"),
        Version("20.0.0"),
        Version("20.0.2"),
        Version("21.0.0"),
        Version("21.0.1"),
    ]


def test_cli_list_qtcreator(monkeypatch, capsys):
    monkeypatch.setattr(
        "aqt.archives.QtCreatorArchives.list_versions",
        lambda base, timeout, include_archive=False: (
            [Version("14.0.2"), Version("20.0.0"), Version("21.0.0"), Version("21.0.1")]
            if include_archive
            else [Version("20.0.0"), Version("21.0.0"), Version("21.0.1")]
        ),
    )

    cli = Cli()
    assert cli.run(["list-qtcreator"]) == 0
    assert capsys.readouterr().out == "20.0.0\n21.0.0 21.0.1\n"

    assert cli.run(["list-qtcreator", "--latest-version"]) == 0
    assert capsys.readouterr().out == "21.0.1\n"

    assert cli.run(["list-qtcreator", "--archive", "--spec", "14.0"]) == 0
    assert capsys.readouterr().out == "14.0.2\n"


def test_cli_install_qtcreator_end_to_end(monkeypatch, tmp_path: Path):
    src = tmp_path / "src"
    (src / "bin").mkdir(parents=True)
    (src / "bin" / "qtcreator").write_text("#!/bin/sh\necho 21.0.0\n", encoding="utf-8")
    archive_bytes_path = tmp_path / "qtcreator.7z"
    with py7zr.SevenZipFile(archive_bytes_path, "w") as szf:
        szf.write(src / "bin" / "qtcreator", "bin/qtcreator")
    archive_bytes = archive_bytes_path.read_bytes()
    archive_hash = hashlib.sha256(archive_bytes).digest()

    monkeypatch.setattr("aqt.installer.multiprocessing.get_context", _MockMultiprocessingContext)
    monkeypatch.setattr("aqt.installer.multiprocessing.Manager", _MockMultiprocessingManager)
    monkeypatch.setattr(
        "aqt.archives.getUrl",
        lambda url, timeout: _listing_html("qtcreator.7z"),
    )
    monkeypatch.setattr("aqt.installer.get_hash", lambda *args, **kwargs: archive_hash)

    downloads: Dict[str, int] = {"count": 0}

    def mock_download(url, out: Path, hash_algo, expected_hash, timeout):
        assert url.endswith("/official_releases/qtcreator/21.0/21.0.0/installer_source/linux_arm64/qtcreator.7z")
        assert expected_hash == archive_hash
        downloads["count"] += 1
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(archive_bytes)

    monkeypatch.setattr("aqt.installer.downloadBinaryFile", mock_download)

    out_dir = tmp_path / "out"
    cli = Cli()
    assert cli.run(["install-qtcreator", "linux_arm64", "21.0.0", "-O", str(out_dir)]) == 0
    assert downloads["count"] == 1
    assert (out_dir / "bin" / "qtcreator").is_file()

    # Second run sees the archive is already installed and skips downloading.
    assert cli.run(["install-qtcreator", "linux_arm64", "21.0.0", "-O", str(out_dir)]) == 0
    assert downloads["count"] == 1
