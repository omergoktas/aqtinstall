#!/usr/bin/env python3
#
# Copyright (C) 2018 Linus Jahn <lnj@kaidan.im>
#               2019-2026 Hiroshi Miura <miurahr@linux.com>
#               2020 Aurélien Gâteau
#               2023 Alberto Mardegan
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
import gc
import itertools
import multiprocessing
import os
import platform
import posixpath
import re
import subprocess
import sys
import tarfile
import time
import zipfile
from contextlib import ExitStack, contextmanager, suppress
from logging import getLogger
from logging.handlers import QueueHandler
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable, Iterator, List, MutableMapping, Optional, Tuple, cast

import py7zr

import aqt
from aqt.archives import QtArchives, QtCreatorArchives, QtPackage, SrcDocExamplesArchives, ToolArchives
from aqt.commercial import CommercialInstaller
from aqt.exceptions import (
    DISK_IS_FULL,
    AqtException,
    ArchiveChecksumError,
    ArchiveConnectionError,
    ArchiveExtractionError,
    ArchiveListError,
    ChecksumDownloadFailure,
    CliInputError,
    CliKeyboardInterrupt,
    DiskAccessNotPermitted,
    EmptyMetadata,
    FileInUseError,
    FileNotOnServer,
    OutOfDiskSpace,
    OutOfMemory,
)
from aqt.helper import (
    ARCHIVES_LOCK,
    RECORDS_FOLDER,
    UNFINISHED_FILE,
    ConnectionBudget,
    MyQueueListener,
    Settings,
    clear_unfinished_downloads,
    download_installer,
    downloadBinaryFile,
    extract_auth,
    file_has_hash,
    get_hash,
    get_os_name,
    get_qt_installer_name,
    prepare_installer,
    redact_credentials,
    retry_on_bad_connection,
    retry_on_errors,
    safely_run_save_output,
    servers_known,
    setup_logging,
    share_connection_budget,
    share_servers_known,
)
from aqt.lock import handed_to_a_program, only_run_in
from aqt.metadata import (
    ArchiveId,
    MetadataFactory,
    QtRepoProperty,
    SimpleSpec,
    Version,
    Versions,
    show_list,
    suggested_follow_up,
)
from aqt.records import (
    INSTALL,
    Record,
    clear_unfinished,
    installed_qt,
    keep_builds_of,
    lock_of,
    uninstall_docs,
    uninstall_qt,
)
from aqt.updater import Updater, dir_for_version
from aqt.workers import Workers

# 7z signature header ("7z\xbc\xaf\x27\x1c")
SEVENZIP_SIGNATURE = b"7z\xbc\xaf\x27\x1c"


class BaseArgumentParser(argparse.ArgumentParser):
    """Global options and subcommand trick"""

    config: Optional[str]
    func: object


class ListArgumentParser(BaseArgumentParser):
    """List-* command parser arguments and options"""

    arch: Optional[str]
    archives: List[str]
    extension: str
    extensions: str
    host: str
    last_version: str
    latest_version: bool
    long: bool
    long_modules: List[str]
    modules: List[str]
    qt_version_spec: str
    spec: str
    target: str
    email: Optional[str]
    pw: Optional[str]
    search_term: Optional[str]


class ListToolArgumentParser(ListArgumentParser):
    """List-tool command options"""

    tool_name: str
    tool_version: str


class ListQtCreatorArgParser(BaseArgumentParser):
    """List-qtcreator command options"""

    archive: bool
    base: Optional[str]
    timeout: Optional[float]
    spec: Optional[str]
    latest_version: bool


class CommonInstallArgParser(BaseArgumentParser):
    """Install-*/install common arguments"""

    target: str
    host: str

    outputdir: Optional[str]
    base: Optional[str]
    timeout: Optional[float]
    external: Optional[str]
    internal: bool
    keep: bool
    archive_dest: Optional[str]
    dry_run: bool


class InstallArgParser(CommonInstallArgParser):
    """Install-qt arguments and options"""

    override: Optional[List[str]]
    arch: Optional[str]
    qt_version: str
    qt_version_spec: str
    version: Optional[str]
    email: Optional[str]
    pw: Optional[str]
    operation_does_not_exist_error: str
    overwrite_target_dir: str
    stop_processes_for_updates: str
    installation_error_with_cancel: str
    installation_error_with_ignore: str
    associate_common_filetypes: str
    telemetry: str

    modules: Optional[List[str]]
    archives: Optional[List[str]]
    noarchives: bool
    autodesktop: bool
    host_folder: Optional[str]


class InstallToolArgParser(CommonInstallArgParser):
    """Install-tool arguments and options"""

    tool_name: str
    tool_variant: Optional[str]


class InstallQtCreatorArgParser(CommonInstallArgParser):
    """Install-qtcreator arguments and options"""

    version: str


class Cli:
    """CLI main class to parse command line argument and launch proper functions."""

    __slot__ = ["parser", "combinations", "logger"]

    UNHANDLED_EXCEPTION_CODE = 254

    # The hosts that Qt's repository keeps builds under. No folder that a Qt build is installed
    # into has one of these names, so install-qt and uninstall-qt tell the two apart by them.
    HOSTS = ["linux", "linux_arm64", "mac", "windows", "windows_arm64", "all_os"]

    def __init__(self) -> None:
        parser = argparse.ArgumentParser(
            prog="aqt",
            description="Another unofficial Qt Installer.\naqt helps you install Qt SDK, tools, examples and others\n",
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
        except KeyboardInterrupt:
            self.logger.error("Stopped by keyboard interrupt.")
            return 1
        except AqtException as e:
            self.logger.error(format(e), exc_info=Settings.print_stacktrace_on_error)
            if e.should_show_help:
                self.show_help()
            return 1
        except Exception as e:
            # If we didn't account for it, and wrap it in an AqtException, it's a bug.
            self.logger.exception(e)  # Print stack trace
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

    def _set_sevenzip(self, external: Optional[str]) -> Optional[str]:
        sevenzip = external
        if sevenzip is None:
            return None
        try:
            subprocess.run(
                [sevenzip, "--help"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return sevenzip
        except FileNotFoundError as e:
            raise CliInputError(f"Specified 7zip command executable does not exist: '{sevenzip}'") from e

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
        """Returns the host and the architecture that install-qt and uninstall-qt work with. Their
        first argument is either a host, which comes back with the architecture as given, or the
        folder that a Qt build is installed into, such as gcc_arm64, which names both."""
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
        # A build that the repository keeps under each host is taken from this machine's own
        names = QtRepoProperty.get_host_and_arch(target, folder, version, Cli._get_effective_os_name("all_os"))
        if names is None:
            raise CliInputError(
                f"'{folder}' is neither a host ({', '.join(Cli.HOSTS)}) "
                f"nor the folder of a Qt {version} build for the target {target}."
            )
        return names

    def _check_mirror(self, mirror):
        if mirror is None:
            pass
        elif mirror.startswith("http://") or mirror.startswith("https://") or mirror.startswith("ftp://"):
            pass
        else:
            return False
        return True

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
            except (ArchiveConnectionError, ChecksumDownloadFailure):
                raise  # A server that failed does not say which versions there are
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

        There are three potential behaviors here:
        1. By default, return `temp_dir`, a temporary directory that the caller removes.
        2. If the user has asked to keep archives, but has not specified a destination,
            we return Settings.archive_download_location ("." by default).
        3. If the user has asked to keep archives and specified a destination,
            we create the destination dir if it doesn't exist, and return that directory.
        """
        if not archive_dest:
            return Path(Settings.archive_download_location if keep else temp_dir)
        dest = Path(archive_dest)
        dest.mkdir(parents=True, exist_ok=True)
        return dest

    @contextmanager
    def _folder_for_archives(
        self, packages: List[QtPackage], base_dir: str, archive_dest: Optional[str], keep: bool, dry_run: bool
    ) -> Iterator[Path]:
        """
        Yields the folder for the archives of an install of `packages` into `base_dir`, and keeps
        every other run of aqt out of both folders meanwhile. What a stopped run left unfinished
        there is cleared away: an earlier run's at the start, and this one's when it fails.
        """
        if dry_run:
            yield Path()  # Nothing is downloaded
            return
        with ExitStack() as held:
            if not held.enter_context(_only_run_that_installs(packages, base_dir)):
                yield Path()  # Everything is there already
                return
            clear_unfinished(base_dir)
            # Beside the records, where the next run clears away what a killed one leaves
            records = Path(base_dir, RECORDS_FOLDER)
            try:
                records.mkdir(parents=True, exist_ok=True)  # Not there yet where the disk was too full for a lock
                temp_dir = held.enter_context(TemporaryDirectory(UNFINISHED_FILE, dir=records, ignore_cleanup_errors=True))
            except OSError as e:
                if e.errno in DISK_IS_FULL:
                    raise _out_of_disk_space() from e
                raise
            archives = Cli.choose_archive_dest(archive_dest, keep, temp_dir)
            if archives != Path(temp_dir):
                # A folder that cannot be written to still serves as a cache of archives
                with suppress(DiskAccessNotPermitted):
                    held.enter_context(only_run_in(archives / ARCHIVES_LOCK))
            clear_unfinished_downloads(archives)
            try:
                yield archives
            except BaseException:
                clear_unfinished(base_dir)
                clear_unfinished_downloads(archives)
                raise

    @staticmethod
    def _uninstall(base_dir: str, remove: Callable[[], None]) -> None:
        """Calls `remove`, which removes something from `base_dir`, keeps every other run of aqt out
        of there meanwhile, and clears away afterwards what else a stopped run left unfinished. Not
        before: a removal that was stopped is then the one that `remove` goes on with."""
        if not Path(base_dir, RECORDS_FOLDER).is_dir():
            remove()  # Nothing is recorded there, and a lock would only leave a folder behind
            return
        with only_run_in(lock_of(base_dir)):
            try:
                remove()
            except CliInputError:
                clear_unfinished(base_dir)
                raise
            clear_unfinished(base_dir)

    def run_install_qt(self, args: InstallArgParser):
        """Run install subcommand"""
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
        output_dir = args.outputdir
        if output_dir is None:
            base_dir = os.getcwd()
        else:
            base_dir = output_dir
        if args.timeout is not None:
            timeout = (args.timeout, args.timeout)
        else:
            timeout = (Settings.connection_timeout, Settings.response_timeout)
        modules = args.modules
        sevenzip = self._set_sevenzip(args.external)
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

        if hasattr(args, "use_official_installer") and args.use_official_installer is not None:
            if len(args.use_official_installer) not in [0, 2]:
                raise CliInputError(
                    "When providing arguments to --use-official-installer, exactly 2 arguments are required: "
                    "--use-official-installer email password"
                )

            self.logger.info("Using official Qt installer")

            commercial_args = InstallArgParser()

            # Core parameters required by install-qt-official
            commercial_args.target = args.target
            commercial_args.arch = self._set_arch(given_arch, os_name, args.target, qt_version_or_spec)

            commercial_args.version = qt_version

            email = None
            password = None
            if len(args.use_official_installer) == 2:
                email, password = args.use_official_installer
                self.logger.info("Using credentials provided with --use-official-installer")

            # Optional parameters
            commercial_args.email = email or getattr(args, "email", None)
            commercial_args.pw = password or getattr(args, "pw", None)
            commercial_args.outputdir = args.outputdir
            commercial_args.modules = args.modules
            commercial_args.base = getattr(args, "base", None)
            commercial_args.dry_run = getattr(args, "dry_run", False)
            commercial_args.override = None

            ignored_options = []
            if getattr(args, "noarchives", False):
                ignored_options.append("--noarchives")
            if getattr(args, "autodesktop", False):
                ignored_options.append("--autodesktop")
            if getattr(args, "host_folder", None):
                ignored_options.append("--host-folder")
            if getattr(args, "archives", None):
                ignored_options.append("--archives")
            if getattr(args, "timeout", False):
                ignored_options.append("--timeout")
            if getattr(args, "keep", False):
                ignored_options.append("--keep")
            if getattr(args, "archive_dest", False):
                ignored_options.append("--archive_dest")

            if ignored_options:
                self.logger.warning("Options ignored because you requested the official installer:")
                self.logger.warning(", ".join(ignored_options))

            return self.run_install_qt_commercial(commercial_args, print_version=False)

        archives = args.archives
        if args.noarchives:
            if modules is None:
                raise CliInputError("When `--noarchives` is set, the `--modules` option is mandatory.")
            if archives is not None:
                raise CliInputError("Options `--archives` and `--noarchives` are mutually exclusive.")
        else:
            if modules is not None and archives is not None:
                archives.extend(modules)
        nopatch = args.noarchives or (archives is not None and "qtbase" not in archives)  # type: bool
        should_autoinstall: bool = args.autodesktop
        host_folder: Optional[str] = getattr(args, "host_folder", None)
        if host_folder is not None:
            if should_autoinstall:
                raise CliInputError("Options `--host-folder` and `--autodesktop` are mutually exclusive.")
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", host_folder) or host_folder in (".", ".."):
                raise CliInputError(
                    f"Option `--host-folder` takes the name of a Qt build's folder, such as msvc2022_arm64, "
                    f"not '{host_folder}'."
                )
        _version = Version(qt_version)
        base_path = Path(base_dir)

        # Determine if 'all' extra modules should be included
        all_extra = True if modules is not None and "all" in modules else False

        expect_desktop_archdir, autodesk_arch = self._get_autodesktop_dir_and_arch(
            should_autoinstall, os_name, target, base_path, _version, arch, host_folder
        )

        # Main installation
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

        with self._folder_for_archives(qt_archives.get_packages(), base_dir, archive_dest, keep, dry_run) as _archive_dest:
            run_installer(
                qt_archives.get_packages(), base_dir, sevenzip, keep, _archive_dest, dry_run=dry_run, timeout=timeout
            )

            if dry_run:
                return

            if not nopatch:
                Updater.update(target_config, base_path, expect_desktop_archdir)
            else:
                Updater.patch_modules(target_config, base_path, expect_desktop_archdir)

            # If autodesktop is enabled and we need a desktop installation, do it first
            if should_autoinstall and autodesk_arch is not None:
                is_wasm = arch.startswith("wasm")
                is_msvc = "msvc" in arch
                is_win_desktop_msvc_arm64 = (
                    effective_os_name == "windows"
                    and target == "desktop"
                    and is_msvc
                    and arch.endswith(("arm64", "arm64_cross_compiled"))
                )
                if is_win_desktop_msvc_arm64:
                    qt_type = "MSVC Arm64"
                elif is_wasm:
                    qt_type = "Qt6-WASM"
                else:
                    qt_type = target

                # Create new args for desktop installation
                self.logger.info("")
                self.logger.info(
                    f"Autodesktop will now install {effective_os_name} desktop "
                    f"{qt_version} {autodesk_arch} as required by {qt_type}"
                )

                desktop_args = args
                args.autodesktop = False
                args.host = effective_os_name
                args.target = "desktop"
                args.arch = autodesk_arch

                # Run desktop installation first
                self.run_install_qt(desktop_args)

            else:
                self.logger.info("Finished installation")
                self.logger.info("Time elapsed: {time:.8f} second".format(time=time.perf_counter() - start_time))

    def _run_src_doc_examples(self, flavor, args, cmd_name: Optional[str] = None):
        self.show_aqt_version()
        if getattr(args, "target", None) is not None:
            self._warn_on_deprecated_parameter("target", args.target)
        os_name = args.host
        target = "qt" if os_name == "all_os" else "desktop"
        output_dir = args.outputdir
        if output_dir is None:
            base_dir = os.getcwd()
        else:
            base_dir = output_dir
        keep: bool = args.keep or Settings.always_keep_archives
        archive_dest: Optional[str] = args.archive_dest
        if args.base is not None:
            base = args.base
        else:
            base = Settings.baseurl
        if hasattr(args, "qt_version_spec"):
            qt_version = str(Cli._determine_qt_version(args.qt_version_spec, os_name, target, arch="", base_url=base))
        else:
            qt_version = args.qt_version
            Cli._validate_version_str(qt_version)
        # Override target/os for recent Qt
        if Version(qt_version) in SimpleSpec(">=6.7.0"):
            target = "qt"
            os_name = "all_os"
        if args.timeout is not None:
            timeout = (args.timeout, args.timeout)
        else:
            timeout = (Settings.connection_timeout, Settings.response_timeout)
        sevenzip = self._set_sevenzip(args.external)
        modules = getattr(args, "modules", None)  # `--modules` is invalid for `install-src`
        archives = args.archives
        all_extra = True if modules is not None and "all" in modules else False

        srcdocexamples_archives: SrcDocExamplesArchives = retry_on_bad_connection(
            lambda base_url: SrcDocExamplesArchives(
                flavor,
                os_name,
                target,
                qt_version,
                base=base_url,
                subarchives=archives,
                modules=modules,
                all_extra=all_extra,
                timeout=timeout,
            ),
            base,
        )
        packages = srcdocexamples_archives.get_packages()
        with self._folder_for_archives(packages, base_dir, archive_dest, keep, args.dry_run) as _archive_dest:
            run_installer(packages, base_dir, sevenzip, keep, _archive_dest, dry_run=args.dry_run, timeout=timeout)
            if args.dry_run:
                return
            if flavor in ("doc", "examples"):
                Updater.update_doc_example_paths(Path(base_dir), dir_for_version(Version(qt_version)))
            if getattr(args, "kde", False):
                Updater.patch_kde(os.path.join(base_dir, qt_version, "Src"))
        self.logger.info("Finished installation")

    def run_install_src(self, args):
        """Run src subcommand"""
        if not hasattr(args, "qt_version"):
            base = args.base if hasattr(args, "base") else Settings.baseurl
            args.qt_version = str(
                Cli._determine_qt_version(args.qt_version_spec, args.host, args.target, arch="", base_url=base)
            )
        if args.kde and args.qt_version != "5.15.2":
            raise CliInputError("KDE patch: unsupported version!!")
        start_time = time.perf_counter()
        self._run_src_doc_examples("src", args)
        self.logger.info("Time elapsed: {time:.8f} second".format(time=time.perf_counter() - start_time))

    def run_install_example(self, args):
        """Run example subcommand"""
        start_time = time.perf_counter()
        self._run_src_doc_examples("examples", args, cmd_name="example")
        self.logger.info("Time elapsed: {time:.8f} second".format(time=time.perf_counter() - start_time))

    def run_install_doc(self, args):
        """Run doc subcommand"""
        start_time = time.perf_counter()
        self._run_src_doc_examples("doc", args)
        self.logger.info("Time elapsed: {time:.8f} second".format(time=time.perf_counter() - start_time))

    def run_install_tool(self, args: InstallToolArgParser):
        """Run tool subcommand"""
        start_time = time.perf_counter()
        self.show_aqt_version()
        tool_name = args.tool_name  # such as tools_openssl_x64
        os_name = args.host  # windows, linux and mac
        target = args.target  # desktop, android and ios
        output_dir = args.outputdir
        if output_dir is None:
            base_dir = os.getcwd()
        else:
            base_dir = output_dir
        sevenzip = self._set_sevenzip(args.external)
        keep: bool = args.keep or Settings.always_keep_archives
        archive_dest: Optional[str] = args.archive_dest
        if args.base is not None:
            base = args.base
        else:
            base = Settings.baseurl
        if args.timeout is not None:
            timeout = (args.timeout, args.timeout)
        else:
            timeout = (Settings.connection_timeout, Settings.response_timeout)
        if args.tool_variant is None:
            archive_id = ArchiveId("tools", os_name, target)
            meta = MetadataFactory(archive_id, base_url=base, is_latest_version=True, tool_name=tool_name)
            try:
                archs: List[str] = cast(list, meta.getList())
            except FileNotOnServer as e:
                msg = f"Failed to locate XML data for the tool '{tool_name}'."
                raise ArchiveListError(msg, suggested_action=suggested_follow_up(meta)) from e

        else:
            archs = [args.tool_variant]

        for arch in archs:
            tool_archives: ToolArchives = retry_on_bad_connection(
                lambda base_url: ToolArchives(
                    os_name=os_name,
                    tool_name=tool_name,
                    target=target,
                    base=base_url,
                    arch=arch,
                    timeout=timeout,
                ),
                base,
            )
            packages = tool_archives.get_packages()
            with self._folder_for_archives(packages, base_dir, archive_dest, keep, args.dry_run) as _archive_dest:
                run_installer(packages, base_dir, sevenzip, keep, _archive_dest, dry_run=args.dry_run, timeout=timeout)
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
        sevenzip = self._set_sevenzip(args.external)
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
        packages = qtcreator_archives.get_packages()
        with self._folder_for_archives(packages, base_dir, archive_dest, keep, args.dry_run) as _archive_dest:
            run_installer(
                packages,
                base_dir,
                sevenzip,
                keep,
                _archive_dest,
                dry_run=args.dry_run,
                timeout=timeout,
            )
            if args.dry_run:
                return
        self.logger.info("Finished installation")
        self.logger.info("Time elapsed: {time:.8f} second".format(time=time.perf_counter() - start_time))

    def run_list_qt(self, args: ListArgumentParser):
        """Print versions of Qt, extensions, modules, architectures"""

        if hasattr(args, "use_official_installer") and args.use_official_installer is not None:
            if len(args.use_official_installer) not in [0, 2]:
                raise CliInputError(
                    "When providing arguments to --use-official-installer, exactly 2 arguments are required: "
                    "--use-official-installer email password"
                )

            self.logger.info("Using official Qt installer for search")

            commercial_search_args = ListArgumentParser()

            email = None
            password = None
            if len(args.use_official_installer) == 2:
                email, password = args.use_official_installer
                self.logger.info("Using credentials provided with --use-official-installer")

            commercial_search_args.email = email or getattr(args, "email", None)
            commercial_search_args.pw = password or getattr(args, "pw", None)

            search_target_str = ""
            search_version_str = ""
            if hasattr(args, "target") and args.target is not None:
                search_target_str = args.target
            if hasattr(args, "arch") and args.arch is not None:
                try:
                    version = Version(args.arch)
                    search_version_str = f"{version.major}{version.minor}{version.patch}"
                except Exception as e:
                    self.logger.warning(f"{e}. Ignoring 'arch' value")

            commercial_search_args.search_term = rf"^.*{re.escape(search_version_str)}\.{re.escape(search_target_str)}.*$"

            ignored_options = []
            if getattr(args, "extensions", False):
                ignored_options.append("--extensions")
            if getattr(args, "extension", False):
                ignored_options.append("--extension")
            if getattr(args, "modules", None):
                ignored_options.append("--modules")
            if getattr(args, "long_modules", False):
                ignored_options.append("--long_modules")
            if getattr(args, "spec", False):
                ignored_options.append("--spec")
            if getattr(args, "archives", False):
                ignored_options.append("--archives")
            if getattr(args, "latest-version", False):
                ignored_options.append("--latest-version")

            if ignored_options:
                self.logger.warning("Options ignored because you requested the official installer:")
                self.logger.warning(", ".join(ignored_options))

            return self.run_list_qt_commercial(commercial_search_args, print_version=False)

        if args.extensions:
            self._warn_on_deprecated_parameter("extensions", args.extensions)
            self.logger.warning(
                "The '--extensions' flag will always return an empty list, "
                "because there are no useful arguments for the '--extension' flag."
            )
            print("")
            return
        if args.extension:
            self._warn_on_deprecated_parameter("extension", args.extension)
            self.logger.warning("The '--extension' flag will be ignored.")

        # A version and an architecture, and after them the modules that `--archives` may name
        query = args.modules or args.long_modules or args.archives
        if args.host not in Cli.HOSTS:
            if not args.target or not query:
                raise CliInputError(
                    f"'{args.host}' is not a host ({', '.join(Cli.HOSTS)}). The folder of a Qt build in its place "
                    "needs a target, and `--modules`, `--long-modules` or `--archives` with a version."
                )
            args.host, arch = Cli._host_and_arch(args.host, args.target, query[0], None)
            query.insert(1, cast(str, arch))
        if (args.modules or args.long_modules) and len(query) != 2:
            raise CliInputError(
                "`--modules` and `--long-modules` take a version and an architecture, such as 6.12.1 clang_64, "
                "or a version alone when a folder is given in place of the host."
            )

        if not args.target:
            print(" ".join(ArchiveId.TARGETS_FOR_HOST[args.host]))
            return
        if args.target not in ArchiveId.TARGETS_FOR_HOST[args.host]:
            raise CliInputError("'{0.target}' is not a valid target for host '{0.host}'".format(args))
        if args.modules:
            modules_query = MetadataFactory.ModulesQuery(args.modules[0], args.modules[1])
            modules_ver, is_long = args.modules[0], False
        elif args.long_modules:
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

    def run_list_tool(self, args: ListToolArgumentParser):
        """Print tools"""

        if not args.target:
            print(" ".join(ArchiveId.TARGETS_FOR_HOST[args.host]))
            return
        if args.target not in ArchiveId.TARGETS_FOR_HOST[args.host]:
            raise CliInputError("'{0.target}' is not a valid target for host '{0.host}'".format(args))

        meta = MetadataFactory(
            archive_id=ArchiveId("tools", args.host, args.target),
            tool_name=args.tool_name,
            is_long_listing=args.long,
        )
        show_list(meta)

    def run_list_src_doc_examples(self, args: ListArgumentParser, cmd_type: str):
        target = "qt" if args.host == "all_os" else "desktop"
        version = Cli._determine_qt_version(args.qt_version_spec, args.host, target, arch="")
        if version >= Version("6.7.0"):
            target = "qt"
            host = "all_os"
        else:
            host = args.host
        is_fetch_modules: bool = getattr(args, "modules", False)
        meta = MetadataFactory(
            archive_id=ArchiveId("qt", host, target),
            src_doc_examples_query=MetadataFactory.SrcDocExamplesQuery(cmd_type, version, is_fetch_modules),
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

    def run_install_qt_commercial(self, args: InstallArgParser, print_version: Optional[bool] = True) -> None:
        """Execute commercial Qt installation"""
        if print_version:
            self.show_aqt_version()

        try:
            if args.override:
                username, password, override_args = extract_auth(args.override)
                commercial_installer = CommercialInstaller(
                    target="",  # Empty string as placeholder
                    arch="",
                    version=None,
                    logger=self.logger,
                    base_url=args.base if args.base is not None else Settings.baseurl,
                    override=override_args,
                    no_unattended=not Settings.qt_installer_unattended,
                    username=username or args.email,
                    password=password or args.pw,
                    dry_run=args.dry_run,
                )
            else:
                if not all([args.target, args.arch, args.version]):
                    raise CliInputError("target, arch, and version are required")

                commercial_installer = CommercialInstaller(
                    target=args.target,
                    arch=args.arch,
                    version=args.version,
                    username=args.email,
                    password=args.pw,
                    output_dir=args.outputdir,
                    logger=self.logger,
                    base_url=args.base if args.base is not None else Settings.baseurl,
                    no_unattended=not Settings.qt_installer_unattended,
                    modules=args.modules,
                    dry_run=args.dry_run,
                )

            commercial_installer.install()
            Settings.qt_installer_cleanup()
        except AqtException:
            raise
        except Exception as e:
            raise AqtException(f"Error installing official installer: {e!s}") from e
        finally:
            self.logger.info("Done")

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
        parts named."""
        self.show_aqt_version()
        Cli._validate_version_str(args.qt_version)
        host, given_arch = Cli._host_and_arch(args.host, args.target, args.qt_version, args.arch)
        arch = self._set_arch(given_arch, host, args.target, args.qt_version)
        qt_folder = Cli._qt_folder(Cli._get_effective_os_name(host), arch, Version(args.qt_version))
        base_dir = args.outputdir or os.getcwd()
        self._uninstall(base_dir, lambda: uninstall_qt(base_dir, qt_folder, args.modules))

    def run_uninstall_doc(self, args: InstallArgParser) -> None:
        """Run the uninstall-doc subcommand: removes the documentation of a Qt version that aqt
        installed, or only that of the modules named."""
        self.show_aqt_version()
        Cli._validate_version_str(args.qt_version)
        version_dir = dir_for_version(Version(args.qt_version))
        base_dir = args.outputdir or os.getcwd()
        self._uninstall(base_dir, lambda: uninstall_docs(base_dir, version_dir, args.modules))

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
            choices=["desktop", "winrt", "android", "ios", "wasm", "qt"],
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
            help="Remove only these add-on modules, or parts of Qt itself such as qtsvg, and leave the rest of the Qt; "
            "when the last part of Qt itself goes, the whole Qt does (default: remove the whole Qt)",
        )

    def _set_uninstall_doc_parser(self, uninstall_doc_parser):
        uninstall_doc_parser.set_defaults(func=self.run_uninstall_doc)
        uninstall_doc_parser.add_argument("qt_version", metavar="VERSION", help='Qt version in the format of "6.X.Y"')
        uninstall_doc_parser.add_argument(
            "-O",
            "--outputdir",
            nargs="?",
            help="The output directory the documentation was installed into (default current directory)",
        )
        uninstall_doc_parser.add_argument(
            "-m",
            "--modules",
            nargs="+",
            help="Remove only the documentation of these modules, Qt's own such as qtcore and add-ons alike "
            "(default: remove all documentation of the version)",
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
            choices=["desktop", "winrt", "android", "ios", "wasm", "qt"],
            help="Target SDK",
        )
        install_qt_parser.add_argument(
            "qt_version_spec",
            metavar="(VERSION | SPECIFICATION)",
            help='Qt version in the format of "5.X.Y" or SimpleSpec like "5.X" or "<6.X"',
        )
        install_qt_parser.add_argument(
            "arch",
            nargs="?",
            help="left out when a folder is given in place of the host"
            "\ntarget linux/desktop: linux_gcc_64, gcc_64, wasm_32"
            "\ntarget mac/desktop:   clang_64, wasm_32"
            "\ntarget mac/ios:       ios (<6.12), ios_device, ios_simulator_arm64, ios_simulator_x86_64 (6.12+)"
            "\nwindows/desktop:      win64_msvc2022_64"
            "\n                      win64_msvc2019_64, win32_msvc2019"
            "\n                      win64_msvc2017_64, win32_msvc2017"
            "\n                      win64_msvc2015_64, win32_msvc2015"
            "\n                      win64_mingw81, win32_mingw81"
            "\n                      win64_mingw73, win32_mingw73"
            "\n                      win32_mingw53"
            "\n                      wasm_32"
            "\nwindows/winrt:        win64_msvc2019_winrt_x64, win64_msvc2019_winrt_x86"
            "\n                      win64_msvc2017_winrt_x64, win64_msvc2017_winrt_x86"
            "\n                      win64_msvc2019_winrt_armv7"
            "\n                      win64_msvc2017_winrt_armv7"
            "\nandroid:              Qt 5.14:          android (optional)"
            "\n                      Qt 5.13 or below: android_x86_64, android_arm64_v8a"
            "\n                                        android_x86, android_armv7"
            "\nall_os/wasm:          wasm_singlethread, wasm_multithread",
        )
        self._set_common_options(install_qt_parser)
        self._set_module_options(install_qt_parser)
        self._set_archive_options(install_qt_parser)
        install_qt_parser.add_argument(
            "--noarchives",
            action="store_true",
            help="No base packages; allow mod amendment with --modules option.",
        )
        install_qt_parser.add_argument(
            "--autodesktop",
            action="store_true",
            help="For Qt6 android, ios, wasm, and msvc_arm64 installations, an additional desktop Qt installation is "
            "required. When enabled, this option installs the required desktop version automatically. "
            "It has no effect when the desktop installation is not required.",
        )
        install_qt_parser.add_argument(
            "--host-folder",
            metavar="FOLDER",
            help="For Qt6 android, ios, wasm, and msvc_arm64 installations: the folder of the desktop Qt whose tools "
            "the installation runs, such as msvc2022_arm64, which is written into its qmake and qtpaths scripts and "
            "its target_qt.conf. Without it, aqt looks for an installed desktop Qt, and on Windows it takes a MinGW "
            "build, installed or not. Cannot be combined with --autodesktop.",
        )
        install_qt_parser.add_argument(
            "--use-official-installer",
            nargs="*",
            default=None,
            metavar=("EMAIL", "PASSWORD"),
            help="Use the official Qt installer for installation instead of the aqt downloader. "
            "Can be used without arguments or with email and password: --use-official-installer email password. "
            "This redirects to install-qt-official. "
            "Arguments not compatible with the official installer will be ignored.",
        )

    def _set_install_tool_parser(self, install_tool_parser):
        install_tool_parser.set_defaults(func=self.run_install_tool)
        install_tool_parser.add_argument(
            "host",
            choices=["linux", "linux_arm64", "mac", "windows", "windows_arm64", "all_os"],
            help="host os name",
        )
        install_tool_parser.add_argument(
            "target",
            default=None,
            choices=["desktop", "winrt", "android", "ios", "wasm", "qt"],
            help="Target SDK.",
        )
        install_tool_parser.add_argument("tool_name", help="Name of tool such as tools_ifw, tools_mingw")

        tool_variant_opts = {"nargs": "?", "default": None}
        install_tool_parser.add_argument(
            "tool_variant",
            **tool_variant_opts,
            help="Name of tool variant, such as qt.tools.ifw.41. "
            "Please use 'aqt list-tool' to list acceptable values for this parameter.",
        )
        self._set_common_options(install_tool_parser)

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

    def _set_install_qt_commercial_parser(self, install_qt_commercial_parser: argparse.ArgumentParser) -> None:
        install_qt_commercial_parser.set_defaults(func=self.run_install_qt_commercial)

        # Create mutually exclusive group for override vs standard parameters
        exclusive_group = install_qt_commercial_parser.add_mutually_exclusive_group()
        exclusive_group.add_argument(
            "--override",
            nargs=argparse.REMAINDER,
            help="Will ignore all other parameters and use everything after this parameter as "
            "input for the official Qt installer",
        )

        # Make standard arguments optional when override is used by adding a custom action
        class ConditionalRequiredAction(argparse.Action):
            def __call__(self, parser, namespace, values, option_string=None) -> None:
                if not hasattr(namespace, "override") or not namespace.override:
                    setattr(namespace, self.dest, values)

        install_qt_commercial_parser.add_argument(
            "target",
            nargs="?",
            choices=["desktop", "android", "ios"],
            help="Target platform",
            action=ConditionalRequiredAction,
        )
        install_qt_commercial_parser.add_argument(
            "arch", nargs="?", help="Target architecture", action=ConditionalRequiredAction
        )
        install_qt_commercial_parser.add_argument("version", nargs="?", help="Qt version", action=ConditionalRequiredAction)

        install_qt_commercial_parser.add_argument(
            "--email",
            help="Qt account email",
        )
        install_qt_commercial_parser.add_argument(
            "--pw",
            help="Qt account password",
        )
        install_qt_commercial_parser.add_argument(
            "-m",
            "--modules",
            nargs="*",
            help="Add modules",
        )
        self._set_common_options(install_qt_commercial_parser)

    def _set_list_qt_commercial_parser(self, list_qt_commercial_parser: argparse.ArgumentParser) -> None:
        """Configure parser for list-qt-official command with flexible argument handling."""
        list_qt_commercial_parser.set_defaults(func=self.run_list_qt_commercial)

        list_qt_commercial_parser.add_argument(
            "--email",
            help="Qt account email",
        )
        list_qt_commercial_parser.add_argument(
            "--pw",
            help="Qt account password",
        )

        # Capture all remaining arguments as search terms
        list_qt_commercial_parser.add_argument(
            "search_term",
            nargs="?",  # Zero or one arguments
            help="Search term",
        )

    def run_list_qt_commercial(self, args: ListArgumentParser, print_version: Optional[bool] = True) -> None:
        """Execute Qt commercial package listing."""
        if print_version:
            self.show_aqt_version()

        # Create temporary directory for installer
        temp_dir = Settings.qt_installer_temp_path
        temp_path = Path(temp_dir)
        if not temp_path.exists():
            temp_path.mkdir(parents=True, exist_ok=True)
        else:
            Settings.qt_installer_cleanup()

        # Get installer based on OS
        installer_filename = get_qt_installer_name()
        installer_path = temp_path / installer_filename

        try:
            # Download installer
            self.logger.info(f"Downloading Qt installer to {installer_path}")
            timeout = (Settings.connection_timeout, Settings.response_timeout)
            download_installer(Settings.baseurl, installer_filename, installer_path, timeout)
            installer_path = prepare_installer(installer_path, get_os_name())

            # Build command
            cmd = [str(installer_path), "--accept-licenses", "--accept-obligations", "--confirm-command"]

            if args.email and args.pw:
                cmd.extend(["--email", args.email, "--pw", args.pw])

            cmd.append("search")

            # Add all search terms if present
            if args.search_term:
                cmd.append(args.search_term)

            # Run search
            self.logger.info(f"Running: {redact_credentials(cmd)}")
            output = safely_run_save_output(cmd, Settings.qt_installer_timeout)

            # subprocess.run does not raise on a non-zero exit; without this
            # check a failed installer run would fall through to the success
            # path and the CLI would report success.
            if output.returncode != 0:
                raise AqtException(
                    f"Official installer search failed with exit code {output.returncode}: {output.stderr.strip()}"
                )

            if output.stdout:
                self.logger.info(output.stdout)
                if output.stderr:
                    for line in output.stderr.splitlines():
                        self.logger.warning(line)

        except AqtException:
            raise
        except Exception as e:
            raise AqtException(f"Failed to list Qt official packages: {e}") from e
        finally:
            Settings.qt_installer_cleanup()

    def _warn_on_deprecated_command(self, old_name: str, new_name: str) -> None:
        self.logger.warning(
            f"The command '{old_name}' is deprecated and marked for removal in a future version of aqt.\n"
            f"In the future, please use the command '{new_name}' instead."
        )

    def _warn_on_deprecated_parameter(self, parameter_name: str, value: str):
        self.logger.warning(
            f"The parameter '{parameter_name}' with value '{value}' is deprecated and marked for "
            f"removal in a future version of aqt.\n"
            f"In the future, please omit this parameter."
        )

    def _make_all_parsers(self, subparsers: argparse._SubParsersAction) -> None:
        """Creates all command parsers and adds them to the subparsers"""

        def make_parser_it(cmd: str, desc: str, set_parser_cmd, formatter_class):
            kwargs = {"formatter_class": formatter_class} if formatter_class else {}
            p = subparsers.add_parser(cmd, description=desc, **kwargs)
            set_parser_cmd(p)

        def make_parser_sde(cmd: str, desc: str, action, is_add_kde: bool, is_add_modules: bool = True):
            parser = subparsers.add_parser(cmd, description=desc)
            parser.set_defaults(func=action)
            self._set_common_arguments(parser, is_target_deprecated=True)
            self._set_common_options(parser)
            if is_add_modules:
                self._set_module_options(parser)
            self._set_archive_options(parser)
            if is_add_kde:
                parser.add_argument("--kde", action="store_true", help="patching with KDE patch kit.")

        def make_parser_list_sde(cmd: str, desc: str, cmd_type: str):
            parser = subparsers.add_parser(cmd, description=desc)
            parser.add_argument(
                "host",
                choices=["linux", "linux_arm64", "mac", "windows", "windows_arm64", "all_os"],
                help="host os name",
            )
            parser.add_argument(
                "qt_version_spec",
                metavar="(VERSION | SPECIFICATION)",
                help='Qt version in the format of "5.X.Y" or SimpleSpec like "5.X" or "<6.X"',
            )
            parser.set_defaults(func=lambda args: self.run_list_src_doc_examples(args, cmd_type))

            if cmd_type != "src":
                parser.add_argument("-m", "--modules", action="store_true", help="Print list of available modules")

        # Create install command parsers
        make_parser_it("install-qt", "Install Qt.", self._set_install_qt_parser, argparse.RawTextHelpFormatter)
        make_parser_it(
            "uninstall-qt",
            "Remove a Qt that aqt installed, or only some of its parts.",
            self._set_uninstall_qt_parser,
            None,
        )
        make_parser_it(
            "uninstall-doc",
            "Remove the documentation of a Qt version that aqt installed, or only that of some modules.",
            self._set_uninstall_doc_parser,
            None,
        )
        make_parser_it(
            "list-installed",
            "List the Qt builds that aqt installed into a directory, each with its add-on modules.",
            self._set_list_installed_parser,
            None,
        )
        make_parser_it("install-tool", "Install tools.", self._set_install_tool_parser, None)
        make_parser_it(
            "install-qtcreator",
            "Install prebuilt Qt Creator from official_releases or archive.",
            self._set_install_qtcreator_parser,
            None,
        )
        make_parser_it(
            "install-qt-official",
            "Install Qt with official installer.",
            self._set_install_qt_commercial_parser,
            argparse.RawTextHelpFormatter,
        )
        make_parser_it(
            "list-qt-official",
            "Search packages using Qt official installer.",
            self._set_list_qt_commercial_parser,
            argparse.RawTextHelpFormatter,
        )
        make_parser_sde("install-doc", "Install documentation.", self.run_install_doc, False)
        make_parser_sde("install-example", "Install examples.", self.run_install_example, False)
        make_parser_sde("install-src", "Install source.", self.run_install_src, True, is_add_modules=False)

        # Create list command parsers
        self._make_list_qt_parser(subparsers)
        self._make_list_tool_parser(subparsers)
        self._make_list_qtcreator_parser(subparsers)
        make_parser_list_sde("list-doc", "List documentation archives available (use with install-doc)", "doc")
        make_parser_list_sde("list-example", "List example archives available (use with install-example)", "examples")
        make_parser_list_sde("list-src", "List source archives available (use with install-src)", "src")

        self._make_common_parsers(subparsers)

    def _make_list_qt_parser(self, subparsers: argparse._SubParsersAction):
        """Creates a subparser that works with the MetadataFactory, and adds it to the `subparsers` parameter"""
        list_parser: ListArgumentParser = subparsers.add_parser(
            "list-qt",
            formatter_class=argparse.RawDescriptionHelpFormatter,
            epilog="Examples:\n"
            "$ aqt list-qt mac                                                # print all targets for Mac OS\n"
            "$ aqt list-qt mac desktop                                        # print all versions of Qt 5\n"
            '$ aqt list-qt mac desktop --spec "5.9"                           # print all versions of Qt 5.9\n'
            '$ aqt list-qt mac desktop --spec "5.9" --latest-version          # print latest Qt 5.9\n'
            "$ aqt list-qt mac desktop --modules 5.12.0 clang_64              # print modules for 5.12.0\n"
            "$ aqt list-qt mac desktop --spec 5.9 --modules latest clang_64   # print modules for latest 5.9\n"
            "$ aqt list-qt mac desktop --arch 5.9.9                           # print architectures for "
            "5.9.9/mac/desktop\n"
            "$ aqt list-qt mac desktop --arch latest                          # print architectures for the "
            "latest Qt 5\n"
            "$ aqt list-qt mac desktop --archives 5.9.0 clang_64              # list archives in base Qt "
            "installation\n"
            "$ aqt list-qt mac desktop --archives 5.14.0 clang_64 debug_info  # list archives in debug_info "
            "module\n"
            "$ aqt list-qt all_os wasm --arch 6.8.1                           # print architectures for Qt WASM "
            "6.8.1\n"
            "$ aqt list-qt gcc_arm64 desktop --modules 6.12.1                 # print modules for the Qt 6.12.1 in the "
            "folder gcc_arm64\n",
        )
        list_parser.add_argument(
            "host",
            metavar="(HOST | FOLDER)",
            help=f"host os name: {', '.join(Cli.HOSTS)}; or the folder of a Qt build, such as gcc_arm64, "
            "in place of the host and the architecture, with --modules, --long-modules or --archives",
        )
        list_parser.add_argument(
            "target",
            nargs="?",
            default=None,
            choices=["desktop", "winrt", "android", "ios", "wasm", "qt"],
            help="Target SDK. When omitted, this prints all the targets available for a host OS.",
        )
        list_parser.add_argument(
            "--extension",
            choices=ArchiveId.ALL_EXTENSIONS,
            help="Deprecated since aqt v3.1.0. Use of this flag will emit a warning, but will otherwise be ignored.",
        )
        list_parser.add_argument(
            "--spec",
            type=str,
            metavar="SPECIFICATION",
            help="Filter output so that only versions that match the specification are printed. "
            'IE: `aqt list-qt windows desktop --spec "5.12"` prints all versions beginning with 5.12',
        )
        list_parser.add_argument(
            "--use-official-installer",
            nargs="*",
            default=None,
            metavar=("EMAIL", "PASSWORD"),
            help="Use the official Qt installer for research instead of the aqt researcher. "
            "Can be used without arguments or with email and password: --use-official-installer email password. "
            "This redirects to list-qt-official. "
            "Arguments not compatible with the official installer will be ignored.",
        )
        output_modifier_exclusive_group = list_parser.add_mutually_exclusive_group()
        output_modifier_exclusive_group.add_argument(
            "--modules",
            type=str,
            nargs="+",
            metavar=("(VERSION | latest)", "ARCHITECTURE"),
            help='First arg: Qt version in the format of "5.X.Y", or the keyword "latest". '
            'Second arg: an architecture, which may be printed with the "--arch" flag. '
            "When set, this prints all the modules available for either Qt 5.X.Y or the latest version of Qt.",
        )
        output_modifier_exclusive_group.add_argument(
            "--long-modules",
            type=str,
            nargs="+",
            metavar=("(VERSION | latest)", "ARCHITECTURE"),
            help='First arg: Qt version in the format of "5.X.Y", or the keyword "latest". '
            'Second arg: an architecture, which may be printed with the "--arch" flag. '
            "When set, this prints a table that describes all the modules available "
            "for either Qt 5.X.Y or the latest version of Qt.",
        )
        output_modifier_exclusive_group.add_argument(
            "--extensions",
            type=str,
            metavar="(VERSION | latest)",
            help="Deprecated since v3.1.0. Prints a list of valid arguments for the '--extension' flag. "
            "Since the '--extension' flag is now deprecated, this will always print an empty list.",
        )
        output_modifier_exclusive_group.add_argument(
            "--arch",
            type=str,
            metavar="(VERSION | latest)",
            help='Qt version in the format of "5.X.Y", or the keyword "latest". '
            "When set, this prints all architectures available for either Qt 5.X.Y or the latest version of Qt.",
        )
        output_modifier_exclusive_group.add_argument(
            "--latest-version",
            action="store_true",
            help="print only the newest version available",
        )
        output_modifier_exclusive_group.add_argument(
            "--archives",
            type=str,
            nargs="+",
            help="print the archives available for Qt base or modules. "
            "If two arguments are provided, the first two arguments must be 'VERSION | latest' and "
            "'ARCHITECTURE', and this command will print all archives associated with the base Qt package. "
            "If more than two arguments are provided, the remaining arguments will be interpreted as modules, "
            "and this command will print all archives associated with those modules. "
            "At least two arguments are required.",
        )
        list_parser.set_defaults(func=self.run_list_qt)

    def _make_list_tool_parser(self, subparsers: argparse._SubParsersAction):
        """Creates a subparser that works with the MetadataFactory, and adds it to the `subparsers` parameter"""
        list_parser: ListArgumentParser = subparsers.add_parser(
            "list-tool",
            formatter_class=argparse.RawDescriptionHelpFormatter,
            epilog="Examples:\n"
            "$ aqt list-tool mac desktop                   # print all tools for mac desktop\n"
            "$ aqt list-tool mac desktop tools_ifw         # print all tool variant names for QtIFW\n"
            "$ aqt list-tool mac desktop ifw               # print all tool variant names for QtIFW\n"
            "$ aqt list-tool mac desktop tools_ifw --long  # print tool variant names with metadata for QtIFW\n"
            "$ aqt list-tool mac desktop ifw --long        # print tool variant names with metadata for QtIFW\n",
        )
        list_parser.add_argument(
            "host",
            choices=["linux", "linux_arm64", "mac", "windows", "windows_arm64", "all_os"],
            help="host os name",
        )
        list_parser.add_argument(
            "target",
            nargs="?",
            default=None,
            choices=["desktop", "winrt", "android", "ios", "wasm", "qt"],
            help="Target SDK. When omitted, this prints all the targets available for a host OS.",
        )
        list_parser.add_argument(
            "tool_name",
            nargs="?",
            default=None,
            help='Name of a tool, ie "tools_mingw" or "tools_ifw". '
            "When omitted, this prints all the tool names available for a host OS/target SDK combination. "
            "When present, this prints all the tool variant names available for this tool. ",
        )
        list_parser.add_argument(
            "-l",
            "--long",
            action="store_true",
            help="Long display: shows a table of metadata associated with each tool variant. "
            "On narrow terminals, it displays tool variant names, versions, and release dates. "
            "On terminals wider than 95 characters, it also displays descriptions of each tool.",
        )
        list_parser.set_defaults(func=self.run_list_tool)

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
            help="Seconds a server may take to accept a connection, or send nothing after that (default: from the settings)",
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

    def _make_common_parsers(self, subparsers: argparse._SubParsersAction) -> None:
        help_parser = subparsers.add_parser("help")
        help_parser.set_defaults(func=self.show_help)
        version_parser = subparsers.add_parser("version")
        version_parser.set_defaults(func=self.show_aqt_version)

    def _set_common_options(self, subparser: argparse.ArgumentParser) -> None:
        subparser.add_argument(
            "-O",
            "--outputdir",
            nargs="?",
            help="Target output directory(default current directory)",
        )
        subparser.add_argument(
            "-b",
            "--base",
            nargs="?",
            help="Specify mirror base url such as http://mirrors.ocf.berkeley.edu/qt/, where 'online' folder exist.",
        )
        subparser.add_argument(
            "--timeout",
            nargs="?",
            type=float,
            help="Seconds a server may take to accept a connection, or send nothing after that (default: from the settings)",
        )
        subparser.add_argument("-E", "--external", nargs="?", help="Specify external 7zip command path.")
        subparser.add_argument("--internal", action="store_true", help="Use internal extractor.")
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
            help="Set the destination path for downloaded archives (by default, a temporary directory "
            "in the output directory's .aqtinstall folder).",
        )
        subparser.add_argument(
            "--dry-run",
            action="store_true",
            help="Print what would be downloaded and installed without actually doing it",
        )
        subparser.add_argument(
            "--UNSAFE-allow-missing-hash",
            action="store_true",
            help="UNSAFE: Use an Updates.xml whose checksum cannot be downloaded without checking it, "
            "instead of stopping with an error. Use at your own risk.",
        )

    def _set_module_options(self, subparser):
        subparser.add_argument("-m", "--modules", nargs="*", help="Specify extra modules to install")

    def _set_archive_options(self, subparser):
        subparser.add_argument(
            "--archives",
            nargs="*",
            help="Specify subset of archives to install. Affects the base module and the debug_info module. "
            "(Default: all archives).",
        )

    def _set_common_arguments(self, subparser, *, is_target_deprecated: bool = False):
        """
        install-src/doc/example commands do not require a "target" argument anymore, as of 11/22/2021
        """
        subparser.add_argument(
            "host",
            choices=["linux", "linux_arm64", "mac", "windows", "windows_arm64", "all_os"],
            help="host os name",
        )
        if is_target_deprecated:
            subparser.add_argument(
                "target",
                choices=["desktop", "winrt", "android", "ios", "wasm", "qt"],
                nargs="?",
                help="Ignored. This parameter is deprecated and marked for removal in a future release. "
                "It is present here for backwards compatibility.",
            )
        else:
            subparser.add_argument(
                "target",
                choices=["desktop", "winrt", "android", "ios", "wasm", "qt"],
                help="target sdk",
            )
        subparser.add_argument(
            "qt_version_spec",
            metavar="(VERSION | SPECIFICATION)",
            help='Qt version in the format of "5.X.Y" or SimpleSpec like "5.X" or "<6.X"',
        )

    def _setup_settings(self, args=None):
        # setup logging
        setup_logging()
        self.logger = getLogger("aqt.main")
        # setup settings
        if args is not None and args.config is not None:
            Settings.load_settings(args.config)
        else:
            config = os.getenv("AQT_CONFIG", None)
            if config is not None and os.path.exists(config):
                Settings.load_settings(config)
                self.logger.debug("Load configuration from {}".format(config))
            else:
                Settings.load_settings()

        # Set on every run, so that one command's flag never carries over to the next in the same process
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
        """
        Raise CliInputError if the version is not an acceptable Version.

        :param version_str: The version string to check.
        :param allow_latest: If true, the string "latest" is acceptable.
        :param allow_empty: If true, the empty string is acceptable.
        :param allow_minus: If true, everything after the first '-' in the version will be ignored.
                            This allows acceptance of versions like "1.2.3-0-202101020304"
        """
        if allow_latest and version_str == "latest":
            return
        if not version_str:
            if allow_empty:
                return
            else:
                raise CliInputError("Invalid empty version! Please use the form '5.X.Y'.")
        try:
            if "-" in version_str and allow_minus:
                version_str = version_str[: version_str.find("-")]
            Version(version_str)
        except ValueError as e:
            raise CliInputError(f"Invalid version: '{version_str}'! Please use the form '5.X.Y'.") from e

    def _get_autodesktop_dir_and_arch(
        self,
        should_autoinstall: bool,
        host: str,
        target: str,
        base_path: Path,
        version: Version,
        arch: str,
        host_folder: Optional[str] = None,
    ) -> Tuple[Optional[str], Optional[str]]:
        """Returns expected_desktop_arch_dir, desktop_arch_to_install"""
        is_wasm = arch.startswith("wasm")
        is_msvc = "msvc" in arch
        is_win_desktop_msvc_arm64 = (
            host == "windows" and target == "desktop" and is_msvc and arch.endswith(("arm64", "arm64_cross_compiled"))
        )
        if version < Version("6.0.0") or (
            target not in ["ios", "android", "wasm"] and not is_wasm and not is_win_desktop_msvc_arm64
        ):
            # We only need to worry about the desktop directory for Qt6 mobile or wasm installs.
            if host_folder is not None:
                self.logger.warning("Option `--host-folder` has no effect: this Qt build needs no desktop Qt.")
            return None, None

        # For WASM installations on all_os, we need to choose a default desktop host
        host = Cli._get_effective_os_name(host)

        if host_folder is not None:
            # The caller names the desktop Qt whose tools this build runs, so none is looked for or guessed
            host_path = base_path / dir_for_version(version) / host_folder
            qmake = host_path / "bin" / ("qmake.exe" if host == "windows" else "qmake")
            if qmake.is_file():
                self.logger.info(f"Using the desktop Qt at {host_path}, as `--host-folder` names it")
            else:
                self.logger.warning(
                    f"The desktop Qt that `--host-folder` names is not installed at {host_path}; "
                    f"install it before using this Qt."
                )
            return host_folder, None

        installed_desktop_arch_dir = QtRepoProperty.find_installed_desktop_qt_dir(host, base_path, version, is_msvc=is_msvc)
        if installed_desktop_arch_dir:
            # An acceptable desktop Qt is already installed, so don't do anything.
            self.logger.info(f"Found installed {host}-desktop Qt at {installed_desktop_arch_dir}")
            return installed_desktop_arch_dir.name, None

        try:
            default_desktop_arch = MetadataFactory(ArchiveId("qt", host, "desktop")).fetch_default_desktop_arch(
                version, is_msvc
            )
        except ValueError as e:
            if "Target 'desktop' is invalid" in str(e):
                # Special case for all_os host which doesn't support desktop target
                return None, None
            raise

        desktop_arch_dir = QtRepoProperty.get_arch_dir_name(host, default_desktop_arch, version)
        expected_desktop_arch_path = base_path / dir_for_version(version) / desktop_arch_dir

        if is_win_desktop_msvc_arm64:
            qt_type = "MSVC Arm64"
        elif is_wasm:
            qt_type = "Qt6-WASM"
        else:
            qt_type = target

        if should_autoinstall:
            # No desktop Qt is installed, but the user has requested installation. Find out what to install.
            self.logger.info(f"You are installing the {qt_type} version of Qt")
            return expected_desktop_arch_path.name, default_desktop_arch
        else:
            self.logger.warning(
                f"You are installing the {qt_type} version of Qt, which requires that the desktop version of Qt "
                f"is also installed. You can install it with the following command:\n"
                f"          `aqt install-qt {host} desktop {version} {default_desktop_arch}`"
            )
            return expected_desktop_arch_path.name, None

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


def _out_of_disk_space() -> OutOfDiskSpace:
    return OutOfDiskSpace(
        "Insufficient disk space to complete installation.",
        suggested_action=[
            "Check available disk space.",
            "Check size requirements for installation.",
        ],
    )


@contextmanager
def _only_run_that_installs(packages: List[QtPackage], base_dir: str) -> Iterator[bool]:
    """
    Keeps every other run of aqt out of `base_dir` while `packages` are installed there. Yields
    False where nothing can be written but all of them are installed already, so that such a run
    ends well.
    """
    with ExitStack() as held:
        may_write = True
        try:
            held.enter_context(only_run_in(lock_of(base_dir)))
            records = lock_of(base_dir).parent
            if records.is_dir() and not os.access(records, os.W_OK):  # The lock's file may be there already
                raise DiskAccessNotPermitted(
                    f"Failed to write to {records}: Permission denied",
                    suggested_action=["Check that the folder is writable and does not hold files owned by another user."],
                )
        except DiskAccessNotPermitted:
            if not all(Record.of(base_dir, qt_package).is_whole() for qt_package in packages):
                raise
            may_write = False
        yield may_write


def run_installer(
    archives: List[QtPackage],
    base_dir: str,
    sevenzip: Optional[str],
    keep: bool,
    archive_dest: Path,
    dry_run: bool = False,
    timeout: Optional[Tuple[float, float]] = None,
):
    """
    Installs the archives, each in a worker process.

    An archive that an earlier run installed in full is passed over, so a run that was cut off
    goes on where it stopped, and a run that asks for more than is there fetches only the rest.
    No other run of aqt works in `base_dir` or `archive_dest` meanwhile. `timeout` holds the seconds
    to wait for a connection and for an answer, by default those of the settings.
    """
    if dry_run:
        _install(archives, base_dir, sevenzip, keep, archive_dest, dry_run=True)
        return
    with ExitStack() as held:
        if held.enter_context(_only_run_that_installs(archives, base_dir)):
            # A folder of this run's own for the archives lies in the folder that is locked already
            if Path(base_dir, RECORDS_FOLDER) not in archive_dest.parents:
                # One that cannot be written to still serves as a cache of archives
                with suppress(DiskAccessNotPermitted):
                    held.enter_context(only_run_in(archive_dest / ARCHIVES_LOCK))
            keep_builds_of(base_dir, archives)
        _install(archives, base_dir, sevenzip, keep, archive_dest, timeout=timeout)


def _install(
    archives: List[QtPackage],
    base_dir: str,
    sevenzip: Optional[str],
    keep: bool,
    archive_dest: Path,
    dry_run: bool = False,
    timeout: Optional[Tuple[float, float]] = None,
) -> None:
    logger = getLogger("aqt.installer")
    left: List[QtPackage] = []
    for arc in archives:
        if Record.of(base_dir, arc).is_whole():
            if not dry_run:
                logger.info("Already installed: {}".format(arc.archive))
        else:
            left.append(arc)
    installed_already = len(archives) - len(left)

    if dry_run:
        logger.info("DRY RUN: Would download and install the following:")
        for arc in left:
            line_parts = [f"  - {arc.name}: {arc.archive_path}"]

            if hasattr(arc, "package_desc") and arc.package_desc:
                size_match = re.search(r"Size: ([^,]+)", arc.package_desc)
                if size_match:
                    line_parts.append(f" ({size_match.group(1)})")

            if arc.archive_install_path and arc.archive_install_path.strip():
                line_parts.append(f" -> {arc.archive_install_path}")

            logger.info("".join(line_parts))

        logger.info(f"Total packages: {len(left)}")
        if installed_already:
            logger.info(f"Already installed, so not listed: {installed_already}")
        return

    if not left:
        return

    def say_stopped(exception: BaseException) -> None:
        logger.warning(f"Caught {exception.__class__.__name__}, terminating installer workers")

    with Workers() as workers:
        queue = workers.manager.Queue(-1)
        # What a download worker learns of the servers serves all of them: the first large archive
        # shows which server is best, and every archive after it goes there
        known = workers.manager.dict()
        known.update(servers_known())
        # The workers share the install's connections: a large archive downloads alone over all of
        # them, small ones side by side over one each, and a worker unpacks what it has downloaded
        # while the others download on
        budget = ConnectionBudget(workers.manager.Condition(), workers.manager.dict(), Settings.connections)
        listener = MyQueueListener(queue)
        listener.start()
        tasks = [
            (arc, base_dir, sevenzip, queue, archive_dest, Settings.configfile, keep, known, budget, timeout) for arc in left
        ]
        try:
            workers.run(installer, tasks, Settings.concurrency)
        except PermissionError as e:  # subclass of OSError
            say_stopped(e)
            raise DiskAccessNotPermitted.naming_the_file(
                f"Failed to write to base directory at {base_dir}",
                e,
                ["Check that the destination is writable and does not already contain files owned by another user."],
            ) from e
        except OSError as e:
            say_stopped(e)
            if e.errno in DISK_IS_FULL:
                raise _out_of_disk_space() from e
            raise
        except KeyboardInterrupt as e:
            say_stopped(e)
            raise CliKeyboardInterrupt("Installer halted by keyboard interrupt.") from e
        except MemoryError as e:
            say_stopped(e)
            alt_extractor_msg = (
                "Please try using the '--external' flag to specify an alternate 7z extraction tool "
                "(see https://aqtinstall.readthedocs.io/en/latest/cli.html#cmdoption-list-tool-external)"
            )
            if Settings.concurrency > 1:
                docs_url = "https://aqtinstall.readthedocs.io/en/stable/configuration.html#configuration"
                raise OutOfMemory(
                    "Out of memory when downloading and extracting archives in parallel.",
                    suggested_action=[
                        f"Please reduce your 'concurrency' setting (see {docs_url})",
                        alt_extractor_msg,
                    ],
                ) from e
            raise OutOfMemory(
                "Out of memory when downloading and extracting archives.",
                suggested_action=["Please free up more memory.", alt_extractor_msg],
            )
        except Exception as e:
            say_stopped(e)
            raise
        finally:
            # all done, close logging service for sub-processes
            listener.enqueue_sentinel()
            listener.stop()


def _is_7zfile(archive: Path) -> bool:
    """Return True if *archive* starts with the 7z signature header.

    An external ``7z`` binary may be used instead of py7zr, so we
    do not rely on ``py7zr.is_7zfile``. Checking the signature explicitly also
    lets us test for 7z before ``zipfile.is_zipfile``, which can report false
    positives for some Qt ``.7z`` packages on CPython before 3.14
    (python/cpython#72680, see #1042).
    """
    try:
        with open(archive, "rb") as fh:
            return fh.read(len(SEVENZIP_SIGNATURE)) == SEVENZIP_SIGNATURE
    except OSError:
        return False


def installer(*args, **kwargs) -> None:
    """
    Runs `_install_archive` in a worker process. An OSError crosses to the main process without
    Windows' own error code, so a file that another program holds open is told apart here, where
    the code is still known.
    """
    try:
        _install_archive(*args, **kwargs)
    except PermissionError as e:
        if getattr(e, "winerror", None) == 32:
            raise FileInUseError(e.errno, e.strerror, e.filename) from e
        raise


def _install_archive(
    qt_package: QtPackage,
    base_dir: str,
    command: Optional[str],
    queue: multiprocessing.Queue,
    archive_dest: Path,
    settings_ini: str,
    keep: bool,
    known: Optional[MutableMapping[str, float]] = None,
    budget: Optional[ConnectionBudget] = None,
    timeout: Optional[Tuple[float, float]] = None,
) -> None:
    """Installer function to download archive files and extract it."""
    name = qt_package.name
    base_url = qt_package.base_url
    archive: Path = archive_dest / qt_package.archive
    record = Record.of(base_dir, qt_package)
    base_dir = posixpath.join(base_dir, qt_package.archive_install_path)
    start_time = time.perf_counter()
    Settings.load_settings(file=settings_ini)
    # setup queue logger
    setup_logging()
    qh = QueueHandler(queue)
    logger = getLogger()
    for handler in logger.handlers:
        handler.close()
        logger.removeHandler(handler)
    logger.addHandler(qh)
    if known is not None:
        share_servers_known(known)
    if budget is not None:
        share_connection_budget(budget)
    timeout = timeout or (Settings.connection_timeout, Settings.response_timeout)
    hash = get_hash(qt_package.archive_path, Settings.hash_algorithm, timeout) if not Settings.ignore_hash else None

    # A kept archive that an earlier run left in the archive folder serves again, once its
    # checksum matches the one Qt's server gives, so the folder works as a cache of downloads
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

    is_7z = _is_7zfile(archive)
    if tarfile.is_tarfile(archive):
        with tarfile.open(archive) as tar_archive:
            record.begin(qt_package, [m.name + "/" if m.isdir() else m.name for m in tar_archive.getmembers()])
            tar_archive.extractall(filter="tar", path=base_dir)
            record.finish()
    elif is_7z and command is None:
        with py7zr.SevenZipFile(archive, "r") as szf:
            record.begin(qt_package, [f.filename + "/" if f.is_directory else f.filename for f in szf.list()])
            szf.extractall(path=base_dir)
            record.finish()
    elif not is_7z and zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive) as zip_archive:
            record.begin(qt_package, zip_archive.namelist())
            zip_archive.extractall(path=base_dir)
            record.finish()
    elif command is not None:
        # A 7z archive, or a format not recognized here, which the external tool may still know
        command_args = [command, "x", "-aoa", "-bd", "-y", "-o{}".format(base_dir), str(archive)]
        if record.facts:
            # The tool does not say what it unpacks, but an earlier install of the archive did
            record.mark(INSTALL)
        try:
            proc = subprocess.run(command_args, capture_output=True, check=True, text=True, **handed_to_a_program())
            logger.debug(proc.stdout)
        except subprocess.CalledProcessError as cpe:
            msg = "\n".join(filter(None, [f"Extraction error: {cpe.returncode}", cpe.stdout, cpe.stderr]))
            raise ArchiveExtractionError(msg) from cpe
        if record.facts:
            record.finish()
    else:
        raise ArchiveExtractionError(
            f"Unable to extract '{archive.name}': unrecognized archive format (expected tar, 7z or zip)"
        )
    if not keep:
        try:
            os.unlink(archive)
        except (FileNotFoundError, PermissionError) as e:
            # A virus scanner may hold it, and where the file system knows no locks, another run may use it too
            logger.warning(f"Left {archive} in place, which another program may still use: {e.strerror}")
    logger.info("Finished installation of {} in {:.8f}".format(archive.name, time.perf_counter() - start_time))
    gc.collect()
    qh.flush()
    qh.close()
    logger.removeHandler(qh)
