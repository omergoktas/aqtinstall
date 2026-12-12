#!/usr/bin/env python3
#
# Copyright (C) 2018 Linus Jahn <lnj@kaidan.im>
#               2019-2026 Hiroshi Miura <miurahr@linux.com>
#               2020 Aurélien Gâteau
#               2023 Alberto Mardegan
#               2026 Ömer Göktaş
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

import argparse
import errno
import gc
import hashlib
import itertools
import json
import multiprocessing
import os
import platform
import posixpath
import re
import shutil
import signal
import stat
import sys
import tarfile
import time
import zipfile
from logging import getLogger
from logging.handlers import QueueHandler
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Dict, List, MutableMapping, Optional, Set, Tuple

import py7zr

import aqt
from aqt.archives import DocArchives, QtArchives, QtCreatorArchives, QtPackage
from aqt.exceptions import (
    AqtException,
    ArchiveChecksumError,
    ArchiveExtractionError,
    CliInputError,
    CliKeyboardInterrupt,
    DiskAccessNotPermitted,
    EmptyMetadata,
    OutOfDiskSpace,
    OutOfMemory,
)
from aqt.helper import (
    ConnectionBudget,
    MyQueueListener,
    ServerFacts,
    Settings,
    downloadBinaryFile,
    file_has_hash,
    get_hash,
    retry_on_bad_connection,
    retry_on_errors,
    setup_logging,
    share_connection_budget,
    share_servers_known,
)
from aqt.metadata import (
    ArchiveId,
    MetadataFactory,
    QtRepoProperty,
    SimpleSpec,
    Version,
    Versions,
    require_supported_qt,
    show_list,
)
from aqt.updater import Updater, dir_for_version

# 7z signature header ("7z\xbc\xaf\x27\x1c")
SEVENZIP_SIGNATURE = b"7z\xbc\xaf\x27\x1c"

TARGETS = ["desktop", "android", "ios", "wasm"]


class BaseArgumentParser(argparse.ArgumentParser):
    """Global options and subcommand trick"""

    config: Optional[str]
    func: object


class ListArgumentParser(BaseArgumentParser):
    """List-qt command parser arguments and options"""

    arch: Optional[str]
    archives: List[str]
    host: str
    latest_version: bool
    long_modules: List[str]
    modules: List[str]
    spec: Optional[str]
    target: Optional[str]


class ListQtCreatorArgParser(BaseArgumentParser):
    """List-qtcreator command options"""

    archive: bool
    base: Optional[str]
    timeout: Optional[float]
    spec: Optional[str]
    latest_version: bool


class CommonInstallArgParser(BaseArgumentParser):
    """Install-* common arguments"""

    host: str
    outputdir: Optional[str]
    base: Optional[str]
    timeout: Optional[float]
    keep: bool
    archive_dest: Optional[str]
    dry_run: bool


class InstallArgParser(CommonInstallArgParser):
    """Install-qt arguments and options"""

    target: str
    arch: Optional[str]
    qt_version: str
    qt_version_spec: str
    modules: Optional[List[str]]
    archives: Optional[List[str]]
    noarchives: bool
    host_folder: Optional[str]


class InstallDocArgParser(CommonInstallArgParser):
    """Install-doc arguments and options"""

    qt_version: str
    modules: Optional[List[str]]
    archives: Optional[List[str]]


class ListDocArgParser(BaseArgumentParser):
    """List-doc arguments and options"""

    qt_version: str
    modules: bool


class InstallQtCreatorArgParser(CommonInstallArgParser):
    """Install-qtcreator arguments and options"""

    version: str


class Cli:
    """CLI main class to parse command line argument and launch proper functions."""

    __slot__ = ["parser", "combinations", "logger"]

    UNHANDLED_EXCEPTION_CODE = 254

    # The hosts that Qt's repository keeps builds under. No folder that a Qt build is installed
    # into has one of these names, so install-qt tells the two apart by them.
    HOSTS = ["linux", "linux_arm64", "mac", "windows", "windows_arm64", "all_os"]

    def __init__(self) -> None:
        parser = argparse.ArgumentParser(
            prog="aqt",
            description="Command-line installer for Qt SDKs and Qt Creator.\n",
            formatter_class=argparse.RawTextHelpFormatter,
            add_help=True,
        )
        parser.add_argument(
            "-c",
            "--config",
            type=argparse.FileType("r"),
            help="Configuration ini file.",
        )
        subparsers = parser.add_subparsers(
            title="subcommands",
            description="aqt accepts several subcommands:\n"
            "install-* subcommands are commands that install components\n"
            "list-* subcommands are commands that show available components\n",
            help="Please refer to each help message by using '--help' with each subcommand",
        )
        self._make_all_parsers(subparsers)
        parser.set_defaults(func=self.show_help)
        self.parser = parser

    def run(self, arg=None) -> int:
        args = self.parser.parse_args(arg)
        self._setup_settings(args)
        try:
            args.func(args)
            return 0
        except AqtException as e:
            self.logger.error(format(e), exc_info=Settings.print_stacktrace_on_error)
            if e.should_show_help:
                self.show_help()
            return 1
        except Exception as e:
            # If we didn't account for it, and wrap it in an AqtException, it's a bug.
            self.logger.exception(e)
            self.logger.error(
                f"{self._format_aqt_version()}\n"
                f"Working dir: `{os.getcwd()}`\n"
                f"Arguments: `{sys.argv}` Host: `{platform.uname()}`\n"
                "===========================PLEASE FILE A BUG REPORT===========================\n"
                "You have discovered a bug in aqt.\n"
                "Please file a bug report at https://github.com/omergoktas/aqtinstall/issues\n"
                "Please remember to include a copy of this program's output in your report."
            )
            return Cli.UNHANDLED_EXCEPTION_CODE

    @staticmethod
    def _set_arch(arch: Optional[str], os_name: str, target: str, qt_version_or_spec: str) -> str:
        """Choose a default architecture, if one can be determined"""
        if arch is not None and arch != "":
            return arch
        if os_name == "linux" and target == "desktop":
            return "linux_gcc_64"
        elif os_name == "linux_arm64" and target == "desktop":
            return "linux_gcc_arm64"
        elif os_name == "mac" and target == "desktop":
            return "clang_64"
        elif os_name == "mac" and target == "ios":
            try:
                if Version(qt_version_or_spec) >= Version("6.12.0"):
                    raise CliInputError(
                        "Please supply an iOS architecture for Qt 6.12 or newer: "
                        "ios_device, ios_simulator_arm64, or ios_simulator_x86_64.",
                        should_show_help=True,
                    )
            except ValueError:
                pass  # Version specs are resolved before choosing the final default.
            return "ios"
        elif os_name == "windows_arm64" and target == "desktop":
            return "win64_msvc2022_arm64"
        raise CliInputError("Please supply a target architecture.", should_show_help=True)

    @staticmethod
    def _host_and_arch(
        host_or_folder: str, target: str, qt_version_or_spec: str, arch: Optional[str]
    ) -> Tuple[str, Optional[str]]:
        """Returns the host and the architecture that install-qt works with. Its first argument
        is either a host, which comes back with the architecture as given, or the folder that a Qt
        build is installed into, such as gcc_arm64, which names both."""
        if host_or_folder in Cli.HOSTS:
            return host_or_folder, arch
        folder = host_or_folder
        if arch:
            raise CliInputError(
                f"The Qt folder '{folder}' names the architecture already. "
                f"Leave out '{arch}', or give a host in place of the folder."
            )
        try:
            version = Version(qt_version_or_spec)
        except ValueError as e:
            raise CliInputError(
                f"A Qt folder belongs to one version of Qt, so give the version in full, "
                f"such as 6.12.0, in place of '{qt_version_or_spec}'."
            ) from e
        names = QtRepoProperty.get_host_and_arch(target, folder, version)
        if names is None:
            raise CliInputError(
                f"'{folder}' is neither a host ({', '.join(Cli.HOSTS)}) "
                f"nor the folder of a Qt {version} build for the target {target}."
            )
        return names

    def _check_mirror(self, mirror: Optional[str]) -> bool:
        if mirror is None:
            return True
        return mirror.startswith(("http://", "https://", "ftp://"))

    @staticmethod
    def _determine_qt_version(qt_version_or_spec: str, host: str, target: str, base_url: str = Settings.baseurl) -> Version:
        """Returns the version that is asked for: the one given in full, or the newest one that
        Qt's repository has for the host and the target among those a specification allows."""
        try:
            version = Version(qt_version_or_spec)
        except ValueError:
            try:
                spec = SimpleSpec(qt_version_or_spec)
            except ValueError as e:
                raise CliInputError(f"Invalid version or SimpleSpec: '{qt_version_or_spec}'\n" + SimpleSpec.usage()) from e
            try:
                newest = MetadataFactory(ArchiveId("qt", host, target), spec=spec, base_url=base_url).fetch_latest_version()
            except AqtException:
                newest = None
            if not newest:
                raise CliInputError(f"No versions of Qt exist for spec={spec} with host={host}, target={target}")
            getLogger("aqt.installer").info(f"Resolved spec '{qt_version_or_spec}' to {newest}")
            version = newest
        require_supported_qt(version)
        return version

    @staticmethod
    def choose_archive_dest(archive_dest: Optional[str], keep: bool, temp_dir: str) -> Path:
        """
        Choose archive download destination, based on context.

        1. By default, return a temp directory that will be removed on program exit.
        2. If the user has asked to keep archives, but has not specified a destination,
            return Settings.archive_download_location ("." by default).
        3. If the user has asked to keep archives and specified a destination,
            create the destination dir if it doesn't exist, and return that directory.
        """
        if not archive_dest:
            return Path(Settings.archive_download_location if keep else temp_dir)
        dest = Path(archive_dest)
        dest.mkdir(parents=True, exist_ok=True)
        return dest

    def run_install_qt(self, args: InstallArgParser):
        """Run install-qt subcommand"""
        start_time = time.perf_counter()
        self.show_aqt_version()
        target: str = args.target
        qt_version_or_spec: str = args.qt_version_spec
        os_name, given_arch = Cli._host_and_arch(args.host, target, qt_version_or_spec, args.arch)
        effective_os_name: str = Cli._get_effective_os_name(os_name)
        arch: str = self._set_arch(given_arch, os_name, target, qt_version_or_spec)
        keep: bool = args.keep or Settings.always_keep_archives
        archive_dest: Optional[str] = args.archive_dest
        dry_run: bool = args.dry_run
        base_dir = os.getcwd() if args.outputdir is None else args.outputdir
        timeout = (
            (args.timeout, args.timeout)
            if args.timeout is not None
            else (Settings.connection_timeout, Settings.response_timeout)
        )
        modules = args.modules
        if args.base is not None:
            if not self._check_mirror(args.base):
                raise CliInputError(
                    "The `--base` option requires a url where the path `online/qtsdkrepository` exists.",
                    should_show_help=True,
                )
            base = args.base
        else:
            base = Settings.baseurl
        qt_version: str = str(Cli._determine_qt_version(qt_version_or_spec, os_name, target, base_url=base))

        if qt_version != qt_version_or_spec:
            arch = self._set_arch(given_arch, os_name, target, qt_version)

        archives = args.archives
        if args.noarchives:
            if modules is None:
                raise CliInputError("When `--noarchives` is set, the `--modules` option is mandatory.")
            if archives is not None:
                raise CliInputError("Options `--archives` and `--noarchives` are mutually exclusive.")
        else:
            if modules is not None and archives is not None:
                archives.extend(modules)
        nopatch = args.noarchives or (archives is not None and "qtbase" not in archives)
        host_folder: Optional[str] = getattr(args, "host_folder", None)
        if host_folder is not None and (not re.fullmatch(r"[A-Za-z0-9_.-]+", host_folder) or host_folder in (".", "..")):
            raise CliInputError(
                f"Option `--host-folder` takes the name of a Qt build's folder, such as msvc2022_arm64, not '{host_folder}'."
            )
        _version = Version(qt_version)
        base_path = Path(base_dir)
        all_extra = modules is not None and "all" in modules

        expect_desktop_archdir = self._get_host_desktop_archdir(os_name, target, base_path, _version, arch, host_folder)

        qt_archives: QtArchives = retry_on_bad_connection(
            lambda base_url: QtArchives(
                os_name,
                target,
                qt_version,
                arch,
                base=base_url,
                subarchives=archives,
                modules=modules,
                all_extra=all_extra,
                is_include_base_package=not args.noarchives,
                timeout=timeout,
            ),
            base,
        )

        target_config = qt_archives.get_target_config()
        target_config.os_name = effective_os_name
        # The record of every archive says which Qt build it is part of, so that
        # list-installed and uninstall-qt find the build's archives again
        qt_folder = Cli._qt_folder(effective_os_name, arch, _version)
        for qt_package in qt_archives.get_packages():
            qt_package.qt_folder = qt_folder

        with TemporaryDirectory() as temp_dir:
            _archive_dest = Cli.choose_archive_dest(archive_dest, keep, temp_dir)
            run_installer(qt_archives.get_packages(), base_dir, keep, _archive_dest, dry_run=dry_run)

            if dry_run:
                return

            if not nopatch:
                Updater.update(target_config, base_path, expect_desktop_archdir)
            else:
                Updater.patch_modules(target_config, base_path, expect_desktop_archdir)

            self.logger.info("Finished installation")
            self.logger.info("Time elapsed: {time:.8f} second".format(time=time.perf_counter() - start_time))

    def run_install_qtcreator(self, args: InstallQtCreatorArgParser):
        """Run install-qtcreator subcommand"""
        start_time = time.perf_counter()
        self.show_aqt_version()
        Cli._validate_version_str(args.version)
        os_name = args.host
        base_dir = os.getcwd() if args.outputdir is None else args.outputdir
        keep: bool = args.keep or Settings.always_keep_archives
        archive_dest: Optional[str] = args.archive_dest
        if args.base is not None:
            if not self._check_mirror(args.base):
                raise CliInputError(
                    "The `--base` option requires a valid mirror URL.",
                    should_show_help=True,
                )
            base = args.base
        else:
            base = Settings.baseurl
        timeout = (
            (args.timeout, args.timeout)
            if args.timeout is not None
            else (Settings.connection_timeout, Settings.response_timeout)
        )
        qtcreator_archives: QtCreatorArchives = retry_on_bad_connection(
            lambda base_url: QtCreatorArchives(
                os_name=os_name,
                version_str=args.version,
                base=base_url,
                timeout=timeout,
            ),
            base,
        )
        with TemporaryDirectory() as temp_dir:
            _archive_dest = Cli.choose_archive_dest(archive_dest, keep, temp_dir)
            run_installer(
                qtcreator_archives.get_packages(),
                base_dir,
                keep,
                _archive_dest,
                dry_run=args.dry_run,
            )
            if args.dry_run:
                return
        self.logger.info("Finished installation")
        self.logger.info("Time elapsed: {time:.8f} second".format(time=time.perf_counter() - start_time))

    def run_install_doc(self, args: InstallDocArgParser) -> None:
        """Run the install-doc subcommand: installs the documentation of a Qt version into the
        Docs folder of the output folder, and names it in the qt.conf of the version's builds."""
        start_time = time.perf_counter()
        self.show_aqt_version()
        Cli._validate_version_str(args.qt_version)
        version = Version(args.qt_version)
        require_supported_qt(version)
        base_dir = os.getcwd() if args.outputdir is None else args.outputdir
        keep: bool = args.keep or Settings.always_keep_archives
        if args.base is not None:
            if not self._check_mirror(args.base):
                raise CliInputError(
                    "The `--base` option requires a url where the path `online/qtsdkrepository` exists.",
                    should_show_help=True,
                )
            base = args.base
        else:
            base = Settings.baseurl
        timeout = (
            (args.timeout, args.timeout)
            if args.timeout is not None
            else (Settings.connection_timeout, Settings.response_timeout)
        )
        modules = args.modules
        doc_archives: DocArchives = retry_on_bad_connection(
            lambda base_url: DocArchives(
                args.qt_version,
                base=base_url,
                subarchives=args.archives,
                modules=modules,
                all_extra=modules is not None and "all" in modules,
                timeout=timeout,
            ),
            base,
        )
        with TemporaryDirectory() as temp_dir:
            _archive_dest = Cli.choose_archive_dest(args.archive_dest, keep, temp_dir)
            run_installer(doc_archives.get_packages(), base_dir, keep, _archive_dest, dry_run=args.dry_run)
        if args.dry_run:
            return
        Updater.update_documentation_path(Path(base_dir), version)
        self.logger.info("Finished installation")
        self.logger.info("Time elapsed: {time:.8f} second".format(time=time.perf_counter() - start_time))

    def run_list_qt(self, args: ListArgumentParser):
        """Print versions of Qt, modules, architectures, and archives"""
        if not args.target:
            print(" ".join(ArchiveId.TARGETS_FOR_HOST[args.host]))
            return
        if args.target not in ArchiveId.TARGETS_FOR_HOST[args.host]:
            raise CliInputError("'{0.target}' is not a valid target for host '{0.host}'".format(args))
        if args.modules:
            assert len(args.modules) == 2, "broken argument parser for list-qt"
            modules_query = MetadataFactory.ModulesQuery(args.modules[0], args.modules[1])
            modules_ver, is_long = args.modules[0], False
        elif args.long_modules:
            assert args.long_modules and len(args.long_modules) == 2, "broken argument parser for list-qt"
            modules_query = MetadataFactory.ModulesQuery(args.long_modules[0], args.long_modules[1])
            modules_ver, is_long = args.long_modules[0], True
        else:
            modules_ver, modules_query, is_long = None, None, False

        for version_str in (modules_ver, args.arch, args.archives[0] if args.archives else None):
            Cli._validate_version_str(version_str, allow_latest=True, allow_empty=True)

        spec = None
        try:
            if args.spec is not None:
                spec = SimpleSpec(args.spec)
        except ValueError as e:
            raise CliInputError(f"Invalid version specification: '{args.spec}'.\n" + SimpleSpec.usage()) from e

        meta = MetadataFactory(
            archive_id=ArchiveId("qt", args.host, args.target),
            spec=spec,
            is_latest_version=args.latest_version,
            modules_query=modules_query,
            is_long_listing=is_long,
            architectures_ver=args.arch,
            archives_query=args.archives,
        )
        show_list(meta)

    def run_list_qtcreator(self, args: ListQtCreatorArgParser):
        """Print available Qt Creator versions"""
        if args.base is not None:
            if not self._check_mirror(args.base):
                raise CliInputError(
                    "The `--base` option requires a valid mirror URL.",
                    should_show_help=True,
                )
            base = args.base
        else:
            base = Settings.baseurl
        timeout = (
            (args.timeout, args.timeout)
            if args.timeout is not None
            else (Settings.connection_timeout, Settings.response_timeout)
        )
        spec = None
        if args.spec is not None:
            try:
                spec = SimpleSpec(args.spec)
            except ValueError as e:
                raise CliInputError(f"Invalid version specification: '{args.spec}'.\n" + SimpleSpec.usage()) from e

        versions = retry_on_bad_connection(
            lambda base_url: QtCreatorArchives.list_versions(base_url, timeout=timeout, include_archive=args.archive),
            base,
        )
        if spec is not None:
            versions = [v for v in versions if v in spec]
        if not versions:
            raise EmptyMetadata("No Qt Creator versions available for this request.")
        if args.latest_version:
            print(versions[-1])
            return
        grouped = ((key, list(group)) for key, group in itertools.groupby(versions, lambda v: (v.major, v.minor)))
        print(format(Versions((i, group) for i, (_, group) in enumerate(grouped))))

    def run_list_doc(self, args: ListDocArgParser) -> None:
        """Run the list-doc subcommand: prints the archives of a Qt version's documentation, or
        the add-on modules that have documentation of their own."""
        Cli._validate_version_str(args.qt_version)
        version = Version(args.qt_version)
        require_supported_qt(version)
        meta = MetadataFactory(
            archive_id=ArchiveId("qt", "all_os", ArchiveId.DOC_TARGET),
            doc_query=MetadataFactory.DocQuery(version, args.modules),
        )
        show_list(meta)

    def show_help(self, args=None):
        """Display help message"""
        self.parser.print_help()

    def _format_aqt_version(self) -> str:
        py_version = platform.python_version()
        py_impl = platform.python_implementation()
        py_build = platform.python_compiler()
        return f"aqtinstall(aqt) v{aqt.__version__} on Python {py_version} [{py_impl} {py_build}]"

    def show_aqt_version(self, args: Optional[list[str]] = None) -> None:
        """Display version information"""
        self.logger.info(self._format_aqt_version())

    @staticmethod
    def _qt_folder(os_name: str, arch: str, version: Version) -> str:
        """Returns the folder of a Qt build under the output folder, such as 6.12.0/gcc_arm64."""
        return posixpath.join(dir_for_version(version), QtRepoProperty.get_arch_dir_name(os_name, arch, version))

    def run_uninstall_qt(self, args: InstallArgParser) -> None:
        """Run the uninstall-qt subcommand: removes a Qt build that aqt installed, or only the
        add-on modules named."""
        self.show_aqt_version()
        Cli._validate_version_str(args.qt_version)
        require_supported_qt(Version(args.qt_version))
        host, given_arch = Cli._host_and_arch(args.host, args.target, args.qt_version, args.arch)
        arch = self._set_arch(given_arch, host, args.target, args.qt_version)
        if not arch:
            raise CliInputError("Please supply a target architecture.", should_show_help=True)
        qt_folder = Cli._qt_folder(Cli._get_effective_os_name(host), arch, Version(args.qt_version))
        uninstall_qt(args.outputdir or os.getcwd(), qt_folder, args.modules)

    def run_list_installed(self, args: InstallArgParser) -> None:
        """Run the list-installed subcommand: prints a line for every Qt build that aqt installed
        into the output folder, the build's folder and then its add-on modules. A build is
        printed only when Qt itself is there in full, and a module only when it is; a warning
        names what is left out."""
        for qt_folder, parts in sorted(installed_qt(args.outputdir or os.getcwd()).items()):
            unfinished = sorted(module or "Qt itself" for module, whole in parts.items() if not whole)
            if unfinished:
                self.logger.warning(f"{qt_folder}: not installed in full: {', '.join(unfinished)}. Run install-qt again.")
            modules = sorted(module for module, whole in parts.items() if module and whole)
            if parts.get(""):
                print(" ".join([qt_folder, *modules]))
            elif "" not in parts:
                self.logger.warning(
                    f"{qt_folder}: aqt has no record of Qt itself there, only of {', '.join(modules) or 'no module'}."
                )

    def _set_uninstall_qt_parser(self, uninstall_qt_parser):
        uninstall_qt_parser.set_defaults(func=self.run_uninstall_qt)
        uninstall_qt_parser.add_argument(
            "host",
            metavar="(HOST | FOLDER)",
            help=f"host os name: {', '.join(Cli.HOSTS)}; or the folder of the Qt build, such as gcc_arm64, "
            "as list-installed prints it, in place of the host and the architecture",
        )
        uninstall_qt_parser.add_argument(
            "target",
            choices=TARGETS,
            help="Target SDK",
        )
        uninstall_qt_parser.add_argument("qt_version", metavar="VERSION", help='Qt version in the format of "6.X.Y"')
        uninstall_qt_parser.add_argument(
            "arch",
            nargs="?",
            help="The architecture the Qt was installed with, such as linux_gcc_64; left out when a folder is given",
        )
        uninstall_qt_parser.add_argument(
            "-O", "--outputdir", nargs="?", help="The output directory the Qt was installed into (default current directory)"
        )
        uninstall_qt_parser.add_argument(
            "-m",
            "--modules",
            nargs="+",
            help="Remove only these add-on modules, and leave the rest of the Qt (default: remove the whole Qt)",
        )

    def _set_list_installed_parser(self, list_installed_parser):
        list_installed_parser.set_defaults(func=self.run_list_installed)
        list_installed_parser.add_argument(
            "-O", "--outputdir", nargs="?", help="The output directory to look in (default current directory)"
        )

    def _set_install_qt_parser(self, install_qt_parser):
        install_qt_parser.set_defaults(func=self.run_install_qt)
        install_qt_parser.add_argument(
            "host",
            metavar="(HOST | FOLDER)",
            help=f"host os name: {', '.join(Cli.HOSTS)}"
            "\nor the folder the Qt build goes into, such as gcc_arm64, macos, msvc2022_64,"
            "\nandroid_arm64_v8a or ios_device, in place of the host and the architecture;"
            "\nthe version must then be given in full",
        )
        install_qt_parser.add_argument(
            "target",
            choices=TARGETS,
            help="Target SDK",
        )
        install_qt_parser.add_argument(
            "qt_version_spec",
            metavar="(VERSION | SPECIFICATION)",
            help='Qt version in the format of "6.X.Y" or SimpleSpec like "6.X" or "<6.X"',
        )
        install_qt_parser.add_argument(
            "arch",
            nargs="?",
            help="left out when a folder is given in place of the host"
            "\ntarget linux/desktop:   linux_gcc_64"
            "\ntarget linux_arm64:     linux_gcc_arm64"
            "\ntarget mac/desktop:     clang_64"
            "\ntarget mac/ios:         ios (<6.12), ios_device, ios_simulator_arm64, ios_simulator_x86_64 (6.12+)"
            "\ntarget windows/desktop: win64_msvc2022_64, win64_msvc2022_arm64_cross_compiled, win64_mingw"
            "\ntarget windows_arm64:   win64_msvc2022_arm64"
            "\ntarget android:         android_arm64_v8a, android_x86_64, android_armv7, android_x86"
            "\ntarget all_os/wasm:     wasm_singlethread, wasm_multithread",
        )
        self._set_common_options(install_qt_parser)
        install_qt_parser.add_argument("-m", "--modules", nargs="*", help="Specify extra modules to install")
        install_qt_parser.add_argument(
            "--archives",
            nargs="*",
            help="Specify subset of archives to install. Affects the base module and the debug_info module. "
            "(Default: all archives).",
        )
        install_qt_parser.add_argument(
            "--noarchives",
            action="store_true",
            help="No base packages; allow mod amendment with --modules option.",
        )
        install_qt_parser.add_argument(
            "--host-folder",
            metavar="FOLDER",
            help="For Qt6 android, ios, wasm, and msvc_arm64 installations: the folder of the desktop Qt whose tools "
            "the installation runs, such as msvc2022_arm64, which is written into its qmake and qtpaths scripts and "
            "its target_qt.conf. Without it, aqt looks for an installed desktop Qt, and on Windows it takes a MinGW "
            "build, installed or not.",
        )

    def _set_install_qtcreator_parser(self, install_qtcreator_parser):
        install_qtcreator_parser.set_defaults(func=self.run_install_qtcreator)
        install_qtcreator_parser.add_argument(
            "host",
            choices=list(QtCreatorArchives.PLATFORMS.keys()),
            help="host os name",
        )
        install_qtcreator_parser.add_argument(
            "version",
            metavar="VERSION",
            help='Qt Creator version in the format of "21.0.0"',
        )
        self._set_common_options(install_qtcreator_parser)

    def _set_install_doc_parser(self, install_doc_parser):
        install_doc_parser.set_defaults(func=self.run_install_doc)
        install_doc_parser.add_argument("qt_version", metavar="VERSION", help='Qt version in the format of "6.X.Y"')
        self._set_common_options(install_doc_parser)
        install_doc_parser.add_argument(
            "-m",
            "--modules",
            nargs="*",
            help="Also install the documentation of these add-on modules, as `list-doc VERSION --modules` "
            "names them, or of all of them with `all`",
        )
        install_doc_parser.add_argument(
            "--archives",
            nargs="*",
            help="Install only these archives of Qt's own documentation, as `list-doc VERSION` names them. "
            "The archive qt5 holds qdoc's shared settings. (Default: all archives).",
        )

    def _make_list_doc_parser(self, subparsers: argparse._SubParsersAction):
        list_parser: ListDocArgParser = subparsers.add_parser(
            "list-doc",
            description="List the archives of a Qt version's documentation, for install-doc's --archives.",
        )
        list_parser.add_argument("qt_version", metavar="VERSION", help='Qt version in the format of "6.X.Y"')
        list_parser.add_argument(
            "-m",
            "--modules",
            action="store_true",
            help="List the add-on modules that have documentation of their own, for install-doc's --modules.",
        )
        list_parser.set_defaults(func=self.run_list_doc)

    def _make_all_parsers(self, subparsers: argparse._SubParsersAction) -> None:
        """Creates all command parsers and adds them to the subparsers"""

        def make_parser(cmd: str, desc: str, set_parser_cmd, formatter_class):
            kwargs = {"formatter_class": formatter_class} if formatter_class else {}
            p = subparsers.add_parser(cmd, description=desc, **kwargs)
            set_parser_cmd(p)

        make_parser("install-qt", "Install Qt.", self._set_install_qt_parser, argparse.RawTextHelpFormatter)
        make_parser(
            "install-qtcreator",
            "Install a pinned version of Qt Creator from official_releases or archive.",
            self._set_install_qtcreator_parser,
            None,
        )
        make_parser(
            "uninstall-qt",
            "Remove a Qt that aqt installed, or only some of its add-on modules.",
            self._set_uninstall_qt_parser,
            None,
        )
        make_parser(
            "list-installed",
            "List the Qt builds that aqt installed into a directory, each with its add-on modules.",
            self._set_list_installed_parser,
            None,
        )
        make_parser(
            "install-doc",
            "Install the documentation of a Qt version, for qdoc, Qt Creator and Qt Assistant.",
            self._set_install_doc_parser,
            None,
        )
        self._make_list_qt_parser(subparsers)
        self._make_list_qtcreator_parser(subparsers)
        self._make_list_doc_parser(subparsers)

        help_parser = subparsers.add_parser("help")
        help_parser.set_defaults(func=self.show_help)
        version_parser = subparsers.add_parser("version")
        version_parser.set_defaults(func=self.show_aqt_version)

    def _make_list_qt_parser(self, subparsers: argparse._SubParsersAction):
        list_parser: ListArgumentParser = subparsers.add_parser(
            "list-qt",
            formatter_class=argparse.RawDescriptionHelpFormatter,
            epilog="Examples:\n"
            "$ aqt list-qt mac                                                # print all targets for Mac OS\n"
            "$ aqt list-qt mac desktop                                        # print all versions of Qt\n"
            '$ aqt list-qt mac desktop --spec "6.12"                          # print all versions of Qt 6.12\n'
            '$ aqt list-qt mac desktop --spec "6.12" --latest-version         # print latest Qt 6.12\n'
            "$ aqt list-qt mac desktop --modules 6.12.1 clang_64              # print modules for 6.12.1\n"
            "$ aqt list-qt mac desktop --arch 6.12.1                          # print architectures for 6.12.1\n"
            "$ aqt list-qt mac desktop --archives 6.12.1 clang_64             # list base archives\n",
        )
        list_parser.add_argument(
            "host",
            choices=Cli.HOSTS,
            help="host os name",
        )
        list_parser.add_argument(
            "target",
            nargs="?",
            default=None,
            choices=TARGETS,
            help="Target SDK. When omitted, this prints all the targets available for a host OS.",
        )
        list_parser.add_argument(
            "--spec",
            type=str,
            metavar="SPECIFICATION",
            help='Filter output so that only versions matching the specification are printed (e.g. "6.12").',
        )
        output_modifier = list_parser.add_mutually_exclusive_group()
        output_modifier.add_argument(
            "--modules",
            type=str,
            nargs=2,
            metavar=("(VERSION | latest)", "ARCHITECTURE"),
            help="Print all modules available for the given Qt version and architecture.",
        )
        output_modifier.add_argument(
            "--long-modules",
            type=str,
            nargs=2,
            metavar=("(VERSION | latest)", "ARCHITECTURE"),
            help="Print a table describing all modules available for the given Qt version and architecture.",
        )
        output_modifier.add_argument(
            "--arch",
            type=str,
            metavar="(VERSION | latest)",
            help="Print all architectures available for the given Qt version.",
        )
        output_modifier.add_argument(
            "--latest-version",
            action="store_true",
            help="Print only the newest version available.",
        )
        output_modifier.add_argument(
            "--archives",
            type=str,
            nargs="+",
            help="Print the archives available for Qt base or specified modules.",
        )
        list_parser.set_defaults(func=self.run_list_qt)

    def _make_list_qtcreator_parser(self, subparsers: argparse._SubParsersAction):
        list_parser: ListQtCreatorArgParser = subparsers.add_parser(
            "list-qtcreator",
            description="List available Qt Creator versions from official_releases (and optionally archive).",
        )
        list_parser.add_argument(
            "--archive",
            action="store_true",
            help="Also include older releases from archive/qtcreator.",
        )
        list_parser.add_argument(
            "-b",
            "--base",
            nargs="?",
            help="Specify mirror base url such as https://download.qt.io.",
        )
        list_parser.add_argument(
            "--timeout",
            nargs="?",
            type=float,
            help="Specify connection timeout for download site.",
        )
        list_parser.add_argument(
            "--spec",
            type=str,
            metavar="SPECIFICATION",
            help='Filter output so that only versions matching the specification are printed (e.g. "21.0").',
        )
        list_parser.add_argument(
            "--latest-version",
            action="store_true",
            help="Print only the newest version available.",
        )
        list_parser.set_defaults(func=self.run_list_qtcreator)

    def _set_common_options(self, subparser: argparse.ArgumentParser) -> None:
        subparser.add_argument(
            "-O",
            "--outputdir",
            nargs="?",
            help="Target output directory (default current directory)",
        )
        subparser.add_argument(
            "-b",
            "--base",
            nargs="?",
            help="Specify mirror base url such as https://download.qt.io.",
        )
        subparser.add_argument(
            "--timeout",
            nargs="?",
            type=float,
            help="Specify connection timeout for download site.",
        )
        subparser.add_argument(
            "-k",
            "--keep",
            action="store_true",
            help="Keep downloaded archive when specified, otherwise remove after install",
        )
        subparser.add_argument(
            "-d",
            "--archive-dest",
            type=str,
            default=None,
            help="Set the destination path for downloaded archives (temp directory by default).",
        )
        subparser.add_argument(
            "--dry-run",
            action="store_true",
            help="Print what would be downloaded and installed without actually doing it",
        )
        subparser.add_argument(
            "--UNSAFE-ignore-hash",
            action="store_true",
            help="UNSAFE: Skip hash verification of downloaded files. Use at your own risk.",
        )
        subparser.add_argument(
            "--UNSAFE-allow-missing-hash",
            action="store_true",
            help="UNSAFE: Use an Updates.xml whose checksum cannot be downloaded without checking it, "
            "instead of stopping with an error. Use at your own risk.",
        )

    def _setup_settings(self, args=None):
        setup_logging()
        self.logger = getLogger("aqt.main")
        if args is not None and args.config is not None:
            Settings.load_settings(args.config)
        else:
            config = os.getenv("AQT_CONFIG", None)
            if config is not None and os.path.exists(config):
                Settings.load_settings(config)
                self.logger.debug("Load configuration from {}".format(config))
            else:
                Settings.load_settings()

        if args is not None and hasattr(args, "UNSAFE_ignore_hash") and args.UNSAFE_ignore_hash:
            self.logger.warning(
                "************************************************************************************************"
            )
            self.logger.warning(
                "Hash verification is disabled. This is UNSAFE and may allow malicious files to be downloaded."
            )
            self.logger.warning(
                "If your install mirror hosts malicious files, you won't be able to know. Use at your own risk."
            )
            self.logger.warning(
                "************************************************************************************************"
            )
            Settings.set_ignore_hash_for_session(True)

        allow_missing_hash = bool(getattr(args, "UNSAFE_allow_missing_hash", False))
        if allow_missing_hash:
            self.logger.warning(
                "An Updates.xml whose checksum cannot be downloaded will be used without a check. This is UNSAFE."
            )
        Settings.set_allow_missing_hash_for_session(allow_missing_hash)

    @staticmethod
    def _validate_version_str(
        version_str: Optional[str],
        *,
        allow_latest: bool = False,
        allow_empty: bool = False,
    ) -> None:
        if allow_latest and version_str == "latest":
            return
        if not version_str:
            if allow_empty:
                return
            raise CliInputError("Invalid empty version! Please use the form '6.X.Y'.")
        try:
            Version(version_str)
        except ValueError as e:
            raise CliInputError(f"Invalid version: '{version_str}'! Please use the form '6.X.Y'.") from e

    def _get_host_desktop_archdir(
        self,
        host: str,
        target: str,
        base_path: Path,
        version: Version,
        arch: str,
        host_folder: Optional[str] = None,
    ) -> Optional[str]:
        """Return the desktop Qt folder name needed by a cross-compiled Qt 6 build, if any."""
        is_wasm = arch.startswith("wasm")
        is_msvc = "msvc" in arch
        is_win_desktop_msvc_arm64 = (
            host == "windows" and target == "desktop" and is_msvc and arch.endswith(("arm64", "arm64_cross_compiled"))
        )
        if target not in ["ios", "android", "wasm"] and not is_wasm and not is_win_desktop_msvc_arm64:
            if host_folder is not None:
                self.logger.warning("Option `--host-folder` has no effect: this Qt build needs no desktop Qt.")
            return None

        host = Cli._get_effective_os_name(host)

        if host_folder is not None:
            host_path = base_path / dir_for_version(version) / host_folder
            qmake = host_path / "bin" / ("qmake.exe" if host == "windows" else "qmake")
            if qmake.is_file():
                self.logger.info(f"Using the desktop Qt at {host_path}, as `--host-folder` names it")
            else:
                self.logger.warning(
                    f"The desktop Qt that `--host-folder` names is not installed at {host_path}; "
                    f"install it before using this Qt."
                )
            return host_folder

        installed_desktop_arch_dir = QtRepoProperty.find_installed_desktop_qt_dir(host, base_path, version, is_msvc=is_msvc)
        if installed_desktop_arch_dir:
            self.logger.info(f"Found installed {host}-desktop Qt at {installed_desktop_arch_dir}")
            return installed_desktop_arch_dir.name

        try:
            default_desktop_arch = MetadataFactory(ArchiveId("qt", host, "desktop")).fetch_default_desktop_arch(
                version, is_msvc
            )
        except ValueError as e:
            if "Target 'desktop' is invalid" in str(e):
                return None
            raise

        desktop_arch_dir = QtRepoProperty.get_arch_dir_name(host, default_desktop_arch, version)
        if is_win_desktop_msvc_arm64:
            qt_type = "MSVC Arm64"
        elif is_wasm:
            qt_type = "Qt6-WASM"
        else:
            qt_type = target

        self.logger.warning(
            f"You are installing the {qt_type} version of Qt, which requires that the desktop version of Qt "
            f"is also installed. You can install it with the following command:\n"
            f"          `aqt install-qt {host} desktop {version} {default_desktop_arch}`"
        )
        return desktop_arch_dir

    @staticmethod
    def _get_effective_os_name(host: str) -> str:
        if host != "all_os":
            return host
        elif sys.platform.startswith("linux"):
            return "linux"
        elif sys.platform == "darwin":
            return "mac"
        else:
            return "windows"


def is_64bit() -> bool:
    """check if running platform is 64bit python."""
    return sys.maxsize > 1 << 32


def run_installer(
    archives: List[QtPackage],
    base_dir: str,
    keep: bool,
    archive_dest: Path,
    dry_run: bool = False,
):
    if dry_run:
        logger = getLogger("aqt.installer")
        logger.info("DRY RUN: Would download and install the following:")
        for arc in archives:
            line_parts = [f"  - {arc.name}: {arc.archive_path}"]
            if hasattr(arc, "package_desc") and arc.package_desc:
                size_match = re.search(r"Size: ([^,]+)", arc.package_desc)
                if size_match:
                    line_parts.append(f" ({size_match.group(1)})")
            if arc.archive_install_path and arc.archive_install_path.strip():
                line_parts.append(f" -> {arc.archive_install_path}")
            logger.info("".join(line_parts))
        logger.info(f"Total packages: {len(archives)}")
        return

    manager = multiprocessing.Manager()
    queue = manager.Queue(-1)
    servers_known = manager.dict()
    budget = ConnectionBudget(manager.Condition(), manager.dict(), Settings.connections)
    listener = MyQueueListener(queue)
    listener.start()

    tasks = [(arc, base_dir, queue, archive_dest, Settings.configfile, keep, servers_known, budget) for arc in archives]
    ctx = multiprocessing.get_context("spawn")
    pool = ctx.Pool(Settings.concurrency, init_worker_sh, (), 4 if is_64bit() else 1)

    def close_worker_pool_on_exception(exception: BaseException):
        logger = getLogger("aqt.installer")
        logger.warning(f"Caught {exception.__class__.__name__}, terminating installer workers")
        pool.terminate()
        pool.join()

    try:
        pool.starmap(installer, tasks)
        pool.close()
        pool.join()
    except PermissionError as e:
        close_worker_pool_on_exception(e)
        raise DiskAccessNotPermitted(
            f"Failed to write to base directory at {base_dir}",
            suggested_action=[
                "Check that the destination is writable and does not already contain files owned by another user."
            ],
        ) from e
    except OSError as e:
        close_worker_pool_on_exception(e)
        if e.errno == errno.ENOSPC:
            raise OutOfDiskSpace(
                "Insufficient disk space to complete installation.",
                suggested_action=[
                    "Check available disk space.",
                    "Check size requirements for installation.",
                ],
            ) from e
        raise
    except KeyboardInterrupt as e:
        close_worker_pool_on_exception(e)
        raise CliKeyboardInterrupt("Installer halted by keyboard interrupt.") from e
    except MemoryError as e:
        close_worker_pool_on_exception(e)
        if Settings.concurrency > 1:
            raise OutOfMemory(
                "Out of memory when downloading and extracting archives in parallel.",
                suggested_action=["Reduce the 'concurrency' setting in settings.ini."],
            ) from e
        raise OutOfMemory(
            "Out of memory when downloading and extracting archives.",
            suggested_action=["Free up more memory."],
        ) from e
    except Exception as e:
        close_worker_pool_on_exception(e)
        raise e from e
    finally:
        listener.enqueue_sentinel()
        listener.stop()


def init_worker_sh() -> None:
    """Initialize worker signal handling"""
    signal.signal(signal.SIGINT, signal.SIG_IGN)


def _is_7zfile(archive: Path) -> bool:
    """Return True if *archive* starts with the 7z signature header.

    Checking the signature explicitly lets us test for 7z before
    ``zipfile.is_zipfile``, which can report false positives for some Qt ``.7z``
    packages on CPython before 3.14 (python/cpython#72680, see #1042).
    """
    try:
        with open(archive, "rb") as fh:
            return fh.read(len(SEVENZIP_SIGNATURE)) == SEVENZIP_SIGNATURE
    except OSError:
        return False


# The folder of the output folder that records which archives are installed there
INSTALLED_RECORDS_FOLDER = ".aqtinstall"
# How many of an archive's files its record names, to tell later that they are still there
FILES_PER_INSTALLED_RECORD = 3


def _installed_record(output_dir: str, qt_package: QtPackage) -> Path:
    """Returns the file that records `qt_package`'s archive as installed into `output_dir`."""
    digest = hashlib.sha256(qt_package.archive_path.encode("utf-8")).hexdigest()[:16]
    return Path(output_dir) / INSTALLED_RECORDS_FOLDER / f"{qt_package.archive}.{digest}.json"


def _files_list_of(record: Path) -> Path:
    """Returns the file beside `record` that lists every file, link and folder its archive
    brought, one a line, a folder with a slash at its end. Uninstalling the archive removes
    them."""
    return record.with_suffix(".files")


def _has_its_files(facts: Dict[str, Any], extracted_to: str) -> bool:
    """Tells whether the files that a record names are still where its archive was unpacked."""
    files = facts.get("files")
    return isinstance(files, list) and bool(files) and all(Path(extracted_to, file).exists() for file in files)


def _is_installed(record: Path, extracted_to: str) -> bool:
    """Tells whether the archive of `record` is installed: it was unpacked in full once, the list
    of what it brought lies beside its record, and the files its record names are still where
    they were unpacked. An archive without that list could not be uninstalled, so it counts as
    not installed, and a later run installs it again and writes the list."""
    try:
        facts = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(facts, dict) and _files_list_of(record).is_file() and _has_its_files(facts, extracted_to)


def _write_whole(file: Path, text: str) -> None:
    """Writes `file` so that it holds either all of `text` or nothing of it."""
    unfinished = file.with_name(file.name + ".part")
    unfinished.write_text(text, encoding="utf-8")
    os.replace(unfinished, file)


def _record_as_installed(record: Path, qt_package: QtPackage, extracted_to: str, names: List[str]) -> None:
    """Records the archive as installed: what it is part of, a few of the files it brought, and
    beside the record the list of everything it brought. An archive that brought no file gets
    no record, and so is installed again by a later run."""
    brought: List[str] = []
    samples: List[str] = []
    for name in names:
        path = Path(extracted_to, name)
        if "\n" in name or "\r" in name:
            continue
        if path.is_symlink():
            brought.append(name)
        elif path.is_file():
            brought.append(name)
            if len(samples) < FILES_PER_INSTALLED_RECORD:
                samples.append(name)
        elif path.is_dir():
            brought.append(name.rstrip("/") + "/")
    if not samples:
        return
    record.parent.mkdir(parents=True, exist_ok=True)
    _write_whole(_files_list_of(record), "".join(name + "\n" for name in brought))
    facts = {
        "archive": qt_package.archive_path,
        "package": qt_package.pkg_update_name,
        "archives_of_package": qt_package.archives_of_package,
        "qt": qt_package.qt_folder,
        "module": qt_package.module,
        "into": qt_package.archive_install_path,
        "files": samples,
    }
    _write_whole(record, json.dumps(facts, indent=1))


def _records_of_qt(output_dir: str) -> List[Tuple[Path, Dict[str, Any]]]:
    """Returns the record of every archive in `output_dir` that is part of a Qt build, with what
    the record says."""
    records: List[Tuple[Path, Dict[str, Any]]] = []
    for record in sorted(Path(output_dir, INSTALLED_RECORDS_FOLDER).glob("*.json")):
        try:
            facts = json.loads(record.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(facts, dict) and isinstance(facts.get("qt"), str) and facts["qt"]:
            records.append((record, facts))
    return records


def installed_qt(output_dir: str) -> Dict[str, Dict[str, bool]]:
    """Returns the Qt builds that aqt installed into `output_dir`, each by its folder there, such
    as 6.12.0/gcc_arm64. A build has its parts by name, Qt itself under the empty name and every
    add-on module under its own, and for each part whether it is there in full: every archive of
    its package has a record with the list of its files beside it, and the files the records
    name are still there, as for install-qt. A part that has no record at all is not among them.
    Nothing is asked of a server."""
    parts: Dict[Tuple[str, str], List[int]] = {}
    for record, facts in _records_of_qt(output_dir):
        there, needed = parts.setdefault((facts["qt"], str(facts.get("module", ""))), [0, 0])
        if _files_list_of(record).is_file() and _has_its_files(facts, os.path.join(output_dir, str(facts.get("into", "")))):
            there += 1
        try:
            needed = max(needed, int(facts.get("archives_of_package", 0)))
        except (TypeError, ValueError):
            pass
        parts[(facts["qt"], str(facts.get("module", "")))] = [there, needed]
    builds: Dict[str, Dict[str, bool]] = {}
    for (qt_folder, module), (there, needed) in parts.items():
        builds.setdefault(qt_folder, {})[module] = there > 0 and there >= needed
    return builds


def _remove_file(path: str) -> None:
    """Removes a file or a link. Windows refuses to remove a read-only file as it is, so there
    the file is made writable first. Elsewhere it is the folder that decides, and a refusal
    stands."""
    try:
        os.unlink(path)
    except PermissionError:
        if os.name != "nt" or os.path.islink(path):
            raise
        os.chmod(path, stat.S_IWRITE)
        os.unlink(path)


def _remove_folder(path: str) -> None:
    """Removes a folder with all it holds, on Windows its read-only files too."""

    def remove_read_only(remove: Any, failed: str, error: BaseException) -> None:
        if os.path.islink(failed) or not os.path.isfile(failed):
            raise error
        os.chmod(failed, stat.S_IWRITE)
        remove(failed)

    if os.name != "nt":
        shutil.rmtree(path)
    else:
        shutil.rmtree(path, onexc=remove_read_only)


def uninstall_qt(output_dir: str, qt_folder: str, modules: Optional[List[str]] = None) -> None:
    """Removes the Qt build that aqt installed into `qt_folder` of `output_dir`, such as
    6.12.0/gcc_arm64, or only the add-on modules named.

    A module goes file by file, from the lists that the records of its archives keep, together
    with every folder that this leaves empty. A file or a folder that an archive which stays
    also brought stays. With `modules` left out, the whole folder of the build goes; an empty list of modules
    removes nothing. Nothing is asked of a server."""
    logger = getLogger("aqt.installer")
    records = [(record, facts) for record, facts in _records_of_qt(output_dir) if facts["qt"] == qt_folder]
    if not records:
        raise CliInputError(
            f"No Qt in '{qt_folder}' is recorded in '{Path(output_dir, INSTALLED_RECORDS_FOLDER)}'. "
            "aqt removes only what it installed itself."
        )
    qt_path = os.path.normpath(os.path.join(output_dir, qt_folder))
    if os.path.islink(qt_path):
        raise CliInputError(f"'{qt_path}' is a link to a folder. Remove the Qt it points to yourself.")

    def forget(record: Path) -> None:
        record.unlink(missing_ok=True)
        _files_list_of(record).unlink(missing_ok=True)

    if modules is None:
        if os.path.isdir(qt_path):
            _remove_folder(qt_path)
        for record, _facts in records:
            forget(record)
        try:
            os.rmdir(os.path.dirname(qt_path))
        except OSError:
            pass  # The version's folder holds other builds, or is the output folder itself
        logger.info(f"Removed Qt from {qt_path}")
        return

    def brought_by(record: Path, facts: Dict[str, Any]) -> List[str]:
        unpacked_to = os.path.join(output_dir, str(facts.get("into", "")))
        names = _files_list_of(record).read_text(encoding="utf-8").splitlines()
        return [os.path.normpath(os.path.join(unpacked_to, name)) for name in names if name]

    # An extension is recorded without its version, however it was asked for
    modules = [module.split("@", 1)[0] for module in modules]
    if "" in modules:
        raise CliInputError("A module to remove needs a name. To remove the whole Qt, leave --modules out.")
    staying: Set[str] = set()
    for record, facts in records:
        if facts.get("module") not in modules:
            try:
                staying.update(brought_by(record, facts))
            except OSError as e:
                raise CliInputError(
                    f"The record '{record}' has no list of its files, so aqt cannot tell which files "
                    "a module shares with it. Install that Qt again, and then remove the module."
                ) from e
    inside = qt_path + os.sep
    real_qt = os.path.realpath(qt_path) + os.sep
    parents_in_qt: Dict[str, bool] = {}

    def lies_in_qt(path: str) -> bool:
        """Tells whether `path` lies in the build's folder itself, and not behind a link in it
        that leads out of it."""
        parent = os.path.dirname(path)
        if parent not in parents_in_qt:
            parents_in_qt[parent] = (os.path.realpath(parent) + os.sep).startswith(real_qt)
        return parents_in_qt[parent]

    for module in dict.fromkeys(modules):
        leaving = [(record, facts) for record, facts in records if facts.get("module") == module]
        if not leaving:
            logger.warning(f"{module} is not recorded as installed in {qt_path}; nothing to remove")
            continue
        removed = 0
        folders: Set[str] = set()
        for record, facts in leaving:
            try:
                paths = brought_by(record, facts)
            except OSError as e:
                raise CliInputError(
                    f"The record of {module} has no list of its files ('{_files_list_of(record)}'). "
                    "Install the module again, and then remove it."
                ) from e
            for path in paths:
                if not path.startswith(inside) or path in staying or not lies_in_qt(path):
                    continue
                if os.path.islink(path) or os.path.isfile(path):
                    _remove_file(path)
                    removed += 1
                    folder = os.path.dirname(path)
                else:
                    folder = path  # A folder that the archive brought, which may hold nothing
                while folder.startswith(inside) and folder not in folders:
                    folders.add(folder)
                    folder = os.path.dirname(folder)
        # The longest path first, so a folder goes before the folder that holds it
        for folder in sorted(folders, key=len, reverse=True):
            if folder in staying:
                continue
            try:
                os.rmdir(folder)
            except OSError:
                pass  # It still holds something that is not the module's, or it is gone
        for record, _facts in leaving:
            forget(record)
        logger.info(f"Removed {module} from {qt_path}: {removed} files")


def installer(
    qt_package: QtPackage,
    base_dir: str,
    queue: multiprocessing.Queue,
    archive_dest: Path,
    settings_ini: str,
    keep: bool,
    servers_known: Optional[MutableMapping[str, ServerFacts]] = None,
    budget: Optional[ConnectionBudget] = None,
) -> None:
    """Download and extract one archive inside a worker process."""
    name = qt_package.name
    base_url = qt_package.base_url
    archive: Path = archive_dest / qt_package.archive
    record = _installed_record(base_dir, qt_package)
    base_dir = posixpath.join(base_dir, qt_package.archive_install_path)
    start_time = time.perf_counter()
    Settings.load_settings(file=settings_ini)
    setup_logging()
    qh = QueueHandler(queue)
    logger = getLogger()
    for handler in logger.handlers:
        handler.close()
        logger.removeHandler(handler)
    logger.addHandler(qh)
    if servers_known is not None:
        share_servers_known(servers_known)
    if budget is not None:
        share_connection_budget(budget)
    if _is_installed(record, base_dir):
        logger.info("Already installed: {}".format(qt_package.archive))
        qh.flush()
        qh.close()
        logger.removeHandler(qh)
        return

    timeout = (Settings.connection_timeout, Settings.response_timeout)
    hash = get_hash(qt_package.archive_path, Settings.hash_algorithm, timeout) if not Settings.ignore_hash else None

    if keep and hash and file_has_hash(archive, Settings.hash_algorithm, hash):
        logger.info("Taken from the archive folder: {}".format(qt_package.archive))
    else:

        def download_bin(_base_url):
            url = posixpath.join(_base_url, qt_package.archive_path)
            logger.debug("Download URL: {}".format(url))
            return downloadBinaryFile(url, archive, Settings.hash_algorithm, hash, timeout)

        retry_on_errors(
            action=lambda: retry_on_bad_connection(download_bin, base_url),
            acceptable_errors=(ArchiveChecksumError,),
            num_retries=Settings.max_retries_on_checksum_error,
            name=f"Downloading {name}",
        )
    gc.collect()

    Path(base_dir).mkdir(parents=True, exist_ok=True)
    is_7z = _is_7zfile(archive)
    names: List[str] = []
    if tarfile.is_tarfile(archive):
        with tarfile.open(archive) as tar_archive:
            names = tar_archive.getnames()
            tar_archive.extractall(filter="tar", path=base_dir)
    elif is_7z:
        with py7zr.SevenZipFile(archive, "r") as szf:
            names = szf.getnames()
            szf.extractall(path=base_dir)
    elif zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as zip_archive:
            names = zip_archive.namelist()
            zip_archive.extractall(path=base_dir)
    else:
        raise ArchiveExtractionError(
            f"Unable to extract '{archive.name}': unrecognized archive format (expected tar, 7z or zip)"
        )
    _record_as_installed(record, qt_package, base_dir, names)
    if not keep:
        os.unlink(archive)
    logger.info("Finished installation of {} in {:.8f}".format(archive.name, time.perf_counter() - start_time))
    gc.collect()
    qh.flush()
    qh.close()
    logger.removeHandler(qh)
