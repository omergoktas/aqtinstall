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
import signal
import sys
import tarfile
import time
import zipfile
from logging import getLogger
from logging.handlers import QueueHandler
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Dict, List, MutableMapping, Optional, Tuple

import py7zr

import aqt
from aqt.archives import QtArchives, QtCreatorArchives, QtPackage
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
from aqt.metadata import ArchiveId, MetadataFactory, QtRepoProperty, SimpleSpec, Version, Versions, show_list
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
            try:
                if Version(qt_version_or_spec) >= Version("6.7.0"):
                    return "linux_gcc_64"
                else:
                    return "gcc_64"
            except ValueError:
                return "gcc_64"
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
        elif target == "android":
            try:
                if Version(qt_version_or_spec) >= Version("5.14.0"):
                    return "android"
            except ValueError:
                pass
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
        names = QtRepoProperty.get_host_and_arch(target, folder, version, Cli._get_effective_os_name("all_os"))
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
    def _determine_qt_version(
        qt_version_or_spec: str, host: str, target: str, arch: str, base_url: str = Settings.baseurl
    ) -> Version:
        def choose_highest(x: Optional[Version], y: Optional[Version]) -> Optional[Version]:
            if x and y:
                return max(x, y)
            return x or y

        def opt_version_for_spec(ext: str, _spec: SimpleSpec) -> Optional[Version]:
            try:
                meta = MetadataFactory(ArchiveId("qt", host, target), spec=_spec, base_url=base_url)
                return meta.fetch_latest_version(ext)
            except AqtException:
                return None

        try:
            return Version(qt_version_or_spec)
        except ValueError:
            pass
        try:
            spec = SimpleSpec(qt_version_or_spec)
        except ValueError as e:
            raise CliInputError(f"Invalid version or SimpleSpec: '{qt_version_or_spec}'\n" + SimpleSpec.usage()) from e
        else:
            version: Optional[Version] = None
            for ext in QtRepoProperty.possible_extensions_for_arch(arch):
                version = choose_highest(version, opt_version_for_spec(ext, spec))
            if not version:
                raise CliInputError(
                    f"No versions of Qt exist for spec={spec} with host={host}, target={target}, arch={arch}"
                )
            getLogger("aqt.installer").info(f"Resolved spec '{qt_version_or_spec}' to {version}")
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
        qt_version_or_spec: str = getattr(args, "qt_version", getattr(args, "qt_version_spec", ""))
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
        if hasattr(args, "qt_version_spec"):
            qt_version: str = str(Cli._determine_qt_version(args.qt_version_spec, os_name, target, arch, base_url=base))
        else:
            qt_version = args.qt_version
            Cli._validate_version_str(qt_version)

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
            "\ntarget linux/desktop:   linux_gcc_64, gcc_64, wasm_32"
            "\ntarget linux_arm64:     linux_gcc_arm64"
            "\ntarget mac/desktop:     clang_64, wasm_32"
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
        self._make_list_qt_parser(subparsers)
        self._make_list_qtcreator_parser(subparsers)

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
        allow_minus: bool = False,
    ) -> None:
        if allow_latest and version_str == "latest":
            return
        if not version_str:
            if allow_empty:
                return
            raise CliInputError("Invalid empty version! Please use the form '6.X.Y'.")
        try:
            if "-" in version_str and allow_minus:
                version_str = version_str[: version_str.find("-")]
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
        if version < Version("6.0.0") or (
            target not in ["ios", "android", "wasm"] and not is_wasm and not is_win_desktop_msvc_arm64
        ):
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


INSTALLED_RECORDS_FOLDER = ".aqtinstall"
FILES_PER_INSTALLED_RECORD = 3


def _installed_record(output_dir: str, qt_package: QtPackage) -> Path:
    """Returns the file that records `qt_package`'s archive as installed into `output_dir`."""
    digest = hashlib.sha256(qt_package.archive_path.encode("utf-8")).hexdigest()[:16]
    return Path(output_dir) / INSTALLED_RECORDS_FOLDER / f"{qt_package.archive}.{digest}.json"


def _has_its_files(facts: Dict[str, Any], extracted_to: str) -> bool:
    """Tells whether the files that a record names are still where its archive was unpacked."""
    files = facts.get("files")
    return isinstance(files, list) and bool(files) and all(Path(extracted_to, file).exists() for file in files)


def _is_installed(record: Path, extracted_to: str) -> bool:
    """Tells whether the archive of `record` is installed: it was unpacked in full once, and the
    files its record names are still where they were unpacked."""
    try:
        facts = json.loads(record.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(facts, dict) and _has_its_files(facts, extracted_to)


def _write_whole(file: Path, text: str) -> None:
    """Writes `file` so that it holds either all of `text` or nothing of it."""
    unfinished = file.with_name(file.name + ".part")
    unfinished.write_text(text, encoding="utf-8")
    os.replace(unfinished, file)


def _record_as_installed(record: Path, qt_package: QtPackage, extracted_to: str, names: List[str]) -> None:
    """Records a few sample files from the archive so later runs skip already-installed archives."""
    samples: List[str] = []
    for name in names:
        if "\n" in name or "\r" in name:
            continue
        path = Path(extracted_to, name)
        if not path.is_symlink() and path.is_file():
            samples.append(name)
            if len(samples) >= FILES_PER_INSTALLED_RECORD:
                break
    if not samples:
        return
    record.parent.mkdir(parents=True, exist_ok=True)
    facts = {
        "archive": qt_package.archive_path,
        "into": qt_package.archive_install_path,
        "files": samples,
    }
    _write_whole(record, json.dumps(facts, indent=1))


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
