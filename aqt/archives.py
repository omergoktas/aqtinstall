#!/usr/bin/env python
#
# Copyright (C) 2018 Linus Jahn <lnj@kaidan.im>
#               2019-2026 Hiroshi Miura <miurahr@linux.com>
#               2020 Gamso
#               2021-2022 David Dalcino
#               2023 Alberto Mardegan
#               2024 tsteven4
#               2025 Alexandre 'Kidev' Poumaroux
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
import posixpath
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from itertools import islice, zip_longest
from logging import getLogger
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
from urllib.parse import urlparse
from xml.etree.ElementTree import Element  # noqa

from bs4 import BeautifulSoup
from defusedxml import ElementTree

from aqt.exceptions import (
    ArchiveConnectionError,
    ArchiveDownloadError,
    ArchiveListError,
    ChecksumDownloadFailure,
    CliInputError,
    MissingChecksumError,
    NoPackageFound,
)
from aqt.helper import Settings, effective_package_name, get_hash, getUrl, ssplit
from aqt.metadata import ArchiveId, MetadataFactory, QtRepoProperty, Version


@dataclass
class UpdateXmls:
    target_folder: str
    xml_text: str


@dataclass
class TargetConfig:
    version: str
    target: str
    arch: str
    os_name: str


@dataclass
class QtPackage:
    name: str
    base_url: str
    archive_path: str
    archive: str
    archive_install_path: str
    package_desc: str
    pkg_update_name: str
    version: Optional[Version] = field(default=None)
    # The add-on module the archive is part of, as `--modules` names it; empty for Qt itself
    module: str = ""
    # How many archives of its package the install takes, which are all of them unless
    # `--archives` names fewer
    archives_of_package: int = 0
    # The folder of the Qt build the archive is part of, under the output folder, such as
    # 6.12.0/gcc_arm64; empty for an archive that is no part of a Qt build
    qt_folder: str = ""

    def __repr__(self):
        v_info = f", version={self.version}" if self.version else ""
        return f"QtPackage(name={self.name}, archive={self.archive}{v_info})"

    def __str__(self):
        v_info = f", version={self.version}" if self.version else ""
        return (
            f"QtPackage(name={self.name}, url={self.archive_path}, archive={self.archive}, desc={self.package_desc}{v_info})"
        )


class ModuleToPackage:
    """
    Holds a mapping of module names to a list of Updates.xml PackageUpdate names.
    For example, we could have the following:
    {"qtcharts": ["qt.qt6.620.addons.qtcharts.arch", qt.qt6.620.qtcharts.arch", qt.620.addons.qtcharts.arch",])
    It also contains a reverse mapping of PackageUpdate names to module names, so that
    lookup of a package name and removal of a module name can be done in constant time.
    Without this reverse mapping, QtArchives._parse_update_xml would run at least one
    linear search on the forward mapping for each module installed.

    The list of PackageUpdate names consists of all the possible names for the PackageUpdate.
    The naming conventions for each PackageUpdate are not predictable, so we need to maintain
    a list of possibilities. While reading Updates.xml, if we encounter any one of the package
    names on this list, we can use it to install the package "qtcharts".

    Once we have installed the package, we need to remove the package "qtcharts" from this
    mapping, so we can keep track of what still needs to be installed.
    """

    def __init__(self, initial_map: Dict[str, List[str]]):
        self._modules_to_packages: Dict[str, List[str]] = initial_map
        self._packages_to_modules: Dict[str, str] = {
            value: key for key, list_of_values in initial_map.items() for value in list_of_values
        }

    def add(self, module_name: str, package_names: List[str]):
        self._modules_to_packages[module_name] = self._modules_to_packages.get(module_name, []) + package_names
        for package_name in package_names:
            assert package_name not in self._packages_to_modules, "Detected a package name collision"
            self._packages_to_modules[package_name] = module_name

    def remove_module_for_package(self, package_name: str):
        module_name = self._packages_to_modules[package_name]
        for package_name in self._modules_to_packages[module_name]:
            self._packages_to_modules.pop(package_name)
        self._modules_to_packages.pop(module_name)

    def has_package(self, package_name: str):
        return package_name in self._packages_to_modules

    def module_of(self, package_name: str) -> Optional[str]:
        """Returns the module that `package_name` is one of the possible packages of."""
        return self._packages_to_modules.get(package_name)

    def get_modules(self) -> Iterable[str]:
        return self._modules_to_packages.keys()

    def __len__(self) -> int:
        return len(self._modules_to_packages)

    def __format__(self, format_spec) -> str:
        return str(sorted(set(self._modules_to_packages.keys())))


@dataclass
class PackageUpdate:
    """
    Data class to hold package data.
    key is its name.
    """

    name: str
    display_name: str
    description: str
    full_version: str
    downloadable_archives: Iterable[str]
    archive_install_paths: Iterable[str]
    base: str

    def __post_init__(self):
        for iter_of_str in self.downloadable_archives, self.archive_install_paths:
            assert isinstance(iter_of_str, Iterable) and not isinstance(iter_of_str, str)
        for _str in self.name, self.display_name, self.description, self.full_version, self.base:
            assert isinstance(_str, str)

    @property
    def version(self):
        return Version.permissive(self.full_version)

    @property
    def effective_name(self) -> str:
        return effective_package_name(self.name)

    @property
    def arch(self):
        return self.effective_name.split(".")[-1]

    def is_base_package(self) -> bool:
        return self.effective_name in (
            f"qt.qt{self.version.major}.{self._version_str()}.{self.arch}",
            f"qt.{self._version_str()}.{self.arch}",
        )

    def _version_str(self) -> str:
        return ("{0.major}{0.minor}" if self.version == Version("5.9.0") else "{0.major}{0.minor}{0.patch}").format(
            self.version
        )


@dataclass(init=False)
class Updates:
    package_updates: List[PackageUpdate]

    def __init__(self) -> None:
        self.package_updates = []

    @staticmethod
    def fromstring(base, update_xml_text: str):
        try:
            update_xml = ElementTree.fromstring(update_xml_text)
        except ElementTree.ParseError as perror:
            raise ArchiveListError(f"Downloaded metadata is corrupted. {perror}") from perror
        updates = Updates()
        extract_xpath = "Operations/Operation[@name='Extract']/Argument"
        for packageupdate in update_xml.iter("PackageUpdate"):
            pkg_name = updates._get_text(packageupdate.find("Name"))
            display_name = updates._get_text(packageupdate.find("DisplayName"))
            full_version = updates._get_text(packageupdate.find("Version"))
            package_desc = updates._get_text(packageupdate.find("Description"))
            archives = updates._get_list(packageupdate.find("DownloadableArchives"))
            archive_install_paths = updates._get_list(None)
            if packageupdate.find(extract_xpath) is not None:
                arc_args = map(
                    lambda x: x.text,
                    islice(packageupdate.iterfind(extract_xpath), 1, None, 2),
                )
                archives = ssplit(", ".join(arc_args))
                path_args = map(
                    lambda x: x.text.replace("@TargetDir@/", "", 1),
                    islice(packageupdate.iterfind(extract_xpath), 0, None, 2),
                )
                archive_install_paths = ssplit(", ".join(path_args))
            updates.package_updates.append(
                PackageUpdate(
                    pkg_name,
                    display_name,
                    package_desc,
                    full_version,
                    archives,
                    archive_install_paths,
                    base,
                )
            )
        return updates

    def get(self, target: Optional[str] = None):
        if target is None:
            return self.package_updates
        for update in self.package_updates:
            if update.name == target:
                return update
        return None

    def get_from(self, arch: str, is_include_base: bool, target_packages: Optional[ModuleToPackage] = None):
        result = []
        for update in self.package_updates:
            # If we asked for `--noarchives`, we don't want the base module
            if not is_include_base and update.is_base_package():
                continue
            if target_packages is not None and not target_packages.has_package(update.effective_name):
                continue
            if arch in update.effective_name:
                result.append(update)
        return result

    def _get_text(self, item: Optional[Element]) -> str:
        if item is not None and item.text is not None:
            return item.text
        return ""

    def _get_list(self, item: Optional[Element]) -> Iterable[str]:
        if item is not None and item.text is not None:
            return ssplit(item.text)
        else:
            return []


class QtArchives:
    """Download and hold Qt archive packages list.
    It access to download.qt.io site and get Update.xml file.
    It parse XML file and store metadata into list of QtPackage object.
    """

    def __init__(
        self,
        os_name: str,
        target: str,
        version_str: str,
        arch: str,
        base: str,
        subarchives: Optional[Iterable[str]] = None,
        modules: Optional[Iterable[str]] = None,
        all_extra: bool = False,
        is_include_base_package: bool = True,
        timeout=(5, 5),
    ):
        self.version: Version = Version(version_str)
        self.target: str = target
        self.arch: str = arch
        self.os_name: str = os_name
        self.all_extra: bool = all_extra
        self.base: str = base
        self.logger = getLogger("aqt.archives")
        self.archives: List[QtPackage] = []
        self.subarchives: Optional[Iterable[str]] = subarchives
        self.mod_list: Set[str] = set(modules or [])
        self.is_include_base_package: bool = is_include_base_package
        self.timeout = timeout
        self._extension_versions = self._validate_extension_requests()
        try:
            self._get_archives()
        except ArchiveDownloadError as e:
            self.handle_missing_updates_xml(e)

    def _validate_extension_requests(self) -> Dict[str, str]:
        """Validate explicit versions before downloading any repository metadata."""
        known = QtRepoProperty.known_extensions(self.version)
        versions: Dict[str, str] = {}
        for module in sorted(self.mod_list):
            if "@" not in module:
                continue
            name, version_text = module.split("@", 1)
            threshold = known.get(name)
            if threshold is None or self.version < threshold:
                raise CliInputError(f"Extension version specifiers are not supported for '{name}' with Qt {self.version}.")
            try:
                version = Version(version_text)
                if version.prerelease or version.build or version.major != self.version.major or version.patch > 9:
                    raise ValueError
            except ValueError as e:
                raise CliInputError(
                    f"Invalid extension version in '{module}': expected {self.version.major}.<minor>.<revision> "
                    "with a single-digit revision."
                ) from e
            folder = f"{version.major}{version.minor}{version.patch}"
            if name in versions and versions[name] != folder:
                raise CliInputError(f"Cannot request multiple versions of extension '{name}' in one installation.")
            versions[name] = folder
        # An explicit version also satisfies an unqualified request for the same extension.
        self.mod_list.difference_update(versions)
        return versions

    def handle_missing_updates_xml(self, e: ArchiveDownloadError):
        msg = f"Failed to locate XML data for Qt version '{self.version}'."
        help_msg = f"Please use 'aqt list-qt {self.os_name} {self.target}' to show versions available."
        raise ArchiveListError(msg, suggested_action=[help_msg]) from e

    def should_filter_archives(self, package_name: str) -> bool:
        """
        This tells us, based on the PackageUpdate.Name property, whether or not the `self.subarchives`
        list should be used to filter out archives that we are not interested in.

        If `package_name` is a base module or a debug_info module, the `subarchives` list will apply to it.
        """
        return package_name in self._base_package_names() or "debug_info" in package_name

    def _version_str(self) -> str:
        return ("{0.major}{0.minor}" if self.version == Version("5.9.0") else "{0.major}{0.minor}{0.patch}").format(
            self.version
        )

    def _arch_ext(self) -> str:
        ext = QtRepoProperty.extension_for_arch(self.arch, self.version)
        return ("_" + ext) if ext else ""

    def _base_module_name(self) -> str:
        """
        This is the name for the base Qt module, whose PackageUpdate.Name property would be
        'qt.123.gcc_64' or 'qt.qt1.123.gcc_64' for Qt 1.2.3, for architecture gcc_64.
        """
        return "qt_base"

    def _base_package_names(self) -> Iterable[str]:
        """
        This is a list of all potential PackageUpdate.Name properties for the base Qt module,
        which would be 'qt.123.gcc_64' or 'qt.qt1.123.gcc_64' for Qt 1.2.3, for architecture gcc_64,
        or 'qt.123.src' or 'qt.qt1.123.src' for the source module.
        """
        return (
            f"qt.qt{self.version.major}.{self._version_str()}.{self.arch}",
            f"qt.{self._version_str()}.{self.arch}",
        )

    def _module_name_suffix(self, module: str) -> str:
        return f"{module}.{self.arch}"

    def _target_packages(self) -> ModuleToPackage:
        """Build mapping between module names and their possible package names"""
        if self.all_extra:
            return ModuleToPackage({})

        base_package = {self._base_module_name(): list(self._base_package_names())}
        target_packages = ModuleToPackage(base_package if self.is_include_base_package else {})

        for module in self.mod_list:
            if "@" in module:
                extension = module.split("@", 1)[0]
                target_packages.add(
                    module,
                    [f"extensions.{extension}.{self._version_str()}.{self._extension_versions[extension]}.{self.arch}"],
                )
                continue
            suffix = self._module_name_suffix(module)
            prefix = "qt.qt{}.{}.".format(self.version.major, self._version_str())
            basic_prefix = "qt.{}.".format(self._version_str())

            # All possible package name formats
            package_names = [
                f"{prefix}{suffix}",
                f"{basic_prefix}{suffix}",
                f"{prefix}addons.{suffix}",
                f"{basic_prefix}addons.{suffix}",
                f"extensions.{module}.{self._version_str()}.{self.arch}",
                f"{prefix}{module}.{self.arch}",  # Qt6.8+ format
                f"{basic_prefix}{module}.{self.arch}",  # Qt6.8+ format
                f"{prefix}addons.{module}.{self.arch}",  # Qt6.8+ addons format
                f"{basic_prefix}addons.{module}.{self.arch}",  # Qt6.8+ addons format
            ]

            target_packages.add(module, list(set(package_names)))  # Remove duplicates

        return target_packages

    def _get_archives(self):
        if self.version >= Version("6.8.0"):
            name = (
                f"qt{self.version.major}_{self._version_str()}"
                f"/qt{self.version.major}_{self._version_str()}{self._arch_ext()}"
            )
        else:
            name = f"qt{self.version.major}_{self._version_str()}{self._arch_ext()}"
        self._get_archives_base(name)
        self._warn_on_unknown_archives()

    def _warn_on_unknown_archives(self) -> None:
        """Warns about names in `--archives` that no archive of this Qt has. Qt's archives differ by
        system, such as icu, which Linux has and macOS does not, so one list may serve them all."""
        if not self.subarchives or not self.is_include_base_package:
            return
        found = {
            package.name
            for package in self.archives
            if self.should_filter_archives(effective_package_name(package.pkg_update_name))
        }
        # install-qt adds the names of --modules to --archives
        modules = {module.split("@", 1)[0] for module in self.mod_list}
        unknown = [archive for archive in dict.fromkeys(self.subarchives) if archive not in found | modules]
        if unknown:
            self.logger.warning(
                f"Qt {self.version} for {self.os_name} {self.target} {self.arch} has no archive named "
                f"{', '.join(unknown)}, so --archives skips {'it' if len(unknown) == 1 else 'them'}."
            )

    def _resolve_os_segment(self) -> str:
        """Return the OS segment used in the repository path.

        Keeps current behavior but centralizes the decision for future changes.
        Examples:
         - windows -> windows_x86
         - linux -> linux_x64
         - linux_arm64 -> linux_arm64
         - windows_arm64 -> windows_arm64
         - android target (>= 6.7) -> all_os
        """
        os_name = self.os_name
        if self.target == "android" and self.version >= Version("6.7.0"):
            return "all_os"
        if os_name == "windows":
            return f"{os_name}_x86"
        if os_name not in {"linux_arm64", "all_os", "windows_arm64"}:
            return f"{os_name}_x64"
        return os_name

    def _main_repo_folder(self, os_segment: str, name: str) -> str:
        """Build the main repository folder path for Updates.xml."""
        return posixpath.join("online/qtsdkrepository", os_segment, self.target, name)

    def _get_archives_base(self, name):
        os_segment = self._resolve_os_segment()
        os_target_folder = self._main_repo_folder(os_segment, name)
        update_xml_url = posixpath.join(os_target_folder, "Updates.xml")
        update_xml_text = self._download_update_xml(update_xml_url)
        update_xmls = [UpdateXmls(os_target_folder, update_xml_text)]

        # Qt 6.8+ introduces separate extension repositories.
        if self.version >= Version("6.8.0"):
            update_xmls.extend(self._collect_extension_update_xmls(os_segment))

        target_packages = self._target_packages()
        for update_xml in update_xmls:
            self._parse_update_xml(update_xml.target_folder, update_xml.xml_text, target_packages)
        self._parse_split_module_repos(os_target_folder, os_segment, target_packages)
        self._check_all_found(target_packages)

    def _needs_split_module_repos(self, target_packages: ModuleToPackage) -> bool:
        """Tells whether the repositories that Qt's server keeps beside the main one for the modules
        it split off must be read: for `--modules all`, and while a module asked for is not found."""
        return self.all_extra or len(target_packages) > 0

    def _takes_all_of_split_module_repos(self) -> bool:
        """Tells whether every package of the repositories split off the main one is taken."""
        return False

    def _parse_split_module_repos(self, os_target_folder: str, os_segment: str, target_packages: ModuleToPackage) -> None:
        """Reads the repositories that Qt's server keeps beside the one at `os_target_folder` for the
        modules it split off, such as qt6_6121_qtlocation beside qt6_6121, as far as they are needed,
        those named after a module asked for first."""
        if not QtRepoProperty.has_split_module_repos(self.version) or not self._needs_split_module_repos(target_packages):
            return
        host = "all_os" if os_segment == "all_os" else self.os_name
        metadata = MetadataFactory(ArchiveId("qt", host, self.target), base_url=self.base)
        try:
            repos = metadata.fetch_split_module_repos(os_target_folder)
        except (ArchiveDownloadError, ArchiveConnectionError) as e:
            self.logger.warning(
                f"Skipping the modules Qt keeps beside '{os_target_folder}': the folder cannot be listed. {e}"
            )
            return
        asked_for = {module.split(".", 1)[0].split("@", 1)[0] for module in target_packages.get_modules()}
        for module, repo in sorted(repos.items(), key=lambda item: item[0] not in asked_for):
            if not self._needs_split_module_repos(target_packages):
                break
            update_xml_text = self._download_update_xml(posixpath.join(repo, "Updates.xml"), silent=True)
            if update_xml_text is None:
                self.logger.warning(f"Skipping the modules in '{repo}': it has no Updates.xml.")
                continue
            self.logger.info(f"Found the repository of {module}")
            self._parse_update_xml(repo, update_xml_text, target_packages, self._takes_all_of_split_module_repos())

    def _compute_extension_arch(self, os_segment: str) -> Optional[str]:
        """Normalize the arch segment for extension repositories (Qt >= 6.8).

        Returns None for versions where extensions are not used.
        """
        if self.version < Version("6.8.0"):
            return None
        arch = self.arch
        # android -> qt{major}_{version}_{abi}, whichever host was named
        if arch.startswith("android"):
            arch = "qt{}_{}_{}".format(self.version.major, self._version_str(), arch.replace("android_", "", 1))
        # windows -> strip win64_ and _cross_compiled
        elif self.os_name == "windows":
            arch = arch.replace("win64_", "", 1).replace("_cross_compiled", "", 1)
        # windows_arm64 -> strip win64_
        elif self.os_name == "windows_arm64":
            arch = arch.replace("win64_", "", 1)
        # linux -> x86_64
        elif self.os_name == "linux":
            arch = "x86_64"
        # linux_arm64 -> arm64
        elif self.os_name == "linux_arm64":
            arch = "arm64"
        return arch

    def _collect_extension_update_xmls(self, os_segment: str) -> List[UpdateXmls]:
        """Collect UpdateXmls entries for known extensions for Qt >= 6.8.

        This function is resilient to missing extensions and can be easily
        extended by adding new names to the extensions list.
        """
        results: List[UpdateXmls] = []
        arch = self._compute_extension_arch(os_segment)
        if arch is None:
            return results
        known = QtRepoProperty.known_extensions(self.version)
        for ext, threshold in known.items():
            root = posixpath.join("online/qtsdkrepository", os_segment, "extensions", ext, self._version_str())
            if threshold is not None and self.version >= threshold:
                explicitly_requested = ext in self._extension_versions or ext in self.mod_list
                if not explicitly_requested and not self.all_extra:
                    continue
                if ext not in self._extension_versions:
                    host = "all_os" if os_segment == "all_os" else self.os_name
                    metadata = MetadataFactory(ArchiveId("qt", host, self.target), base_url=self.base)
                    try:
                        versions = metadata.fetch_extension_versions(self.version, ext)
                    except (ChecksumDownloadFailure, ArchiveDownloadError):
                        versions = {}
                    if not versions:
                        if explicitly_requested:
                            raise NoPackageFound(
                                f"No versions of extension '{ext}' were found for Qt {self.version}.",
                                suggested_action=self.help_msg([ext]),
                            )
                        continue
                    latest = max(versions)
                    self._extension_versions[ext] = versions[latest]
                    self.mod_list.discard(ext)
                    self.mod_list.add(f"{ext}@{latest}")
                    self.logger.info("Selected extension %s@%s", ext, latest)
                root = posixpath.join(root, self._extension_versions[ext])
            extensions_target_folder = posixpath.join(root, arch)
            extensions_xml_url = posixpath.join(extensions_target_folder, "Updates.xml")
            try:
                extensions_xml_text = self._download_update_xml(extensions_xml_url, True)
            except ArchiveDownloadError:
                # In case _download_update_xml failed to get the url because of no extension.
                continue
            else:
                if extensions_xml_text:
                    self.logger.info("Found extension {}".format(ext))
                    results.append(UpdateXmls(extensions_target_folder, extensions_xml_text))
        return results

    def _download_update_xml(self, update_xml_path: str, silent: bool = False) -> Optional[str]:
        """
        Downloads an Updates.xml and checks it against the checksum on Qt's server. With `silent`,
        a file that does not exist gives None instead of an ArchiveDownloadError.
        """
        url = posixpath.join(self.base, update_xml_path)
        if Settings.ignore_hash:
            return getUrl(url, self.timeout, None)
        try:
            xml_hash = get_hash(update_xml_path, Settings.hash_algorithm, self.timeout)
        except ChecksumDownloadFailure as e:
            # Qt's server gives no checksum for a file that does not exist, such as the Updates.xml
            # of a Qt version or an extension it never released, and none when the checksum cannot
            # be reached. Downloading the file tells the two apart, and the file is used without a
            # check only when --UNSAFE-allow-missing-hash asks for that.
            try:
                text = getUrl(url, self.timeout, None)
            except ArchiveDownloadError:
                if silent:
                    return None
                raise
            if not Settings.allow_missing_hash:
                raise MissingChecksumError(
                    f"The checksum of the file '{update_xml_path}' could not be downloaded, so the file cannot be checked."
                ) from e
            self.logger.warning(
                f"Using the file '{update_xml_path}' without a check: its checksum could not be downloaded, "
                "and --UNSAFE-allow-missing-hash allows that."
            )
            return text
        return getUrl(url, self.timeout, xml_hash)

    def _parse_update_xml(
        self,
        os_target_folder: str,
        update_xml_text: str,
        target_packages: Optional[ModuleToPackage],
        take_all: bool = False,
    ) -> None:
        """Adds the archives of the packages in `update_xml_text` that the install takes: those of
        `target_packages`, which it removes from it, or with `--modules all` or `take_all` every one."""
        if not target_packages:
            target_packages = ModuleToPackage({})
        update_xml = Updates.fromstring(self.base, update_xml_text)
        base_url = self.base
        take_all = take_all or self.all_extra
        if take_all:
            package_updates = update_xml.get_from(self.arch, self.is_include_base_package)
        else:
            package_updates = update_xml.get_from(self.arch, self.is_include_base_package, target_packages)
        for packageupdate in package_updates:
            module = self._module_of(packageupdate, target_packages)
            if not take_all:
                target_packages.remove_module_for_package(packageupdate.effective_name)
            should_filter_archives: bool = bool(self.subarchives) and self.should_filter_archives(
                packageupdate.effective_name
            )

            archives_of_package: List[QtPackage] = []
            for archive, archive_install_path in zip_longest(
                packageupdate.downloadable_archives, packageupdate.archive_install_paths, fillvalue=""
            ):
                archive_name = archive.split("-", maxsplit=1)[0]
                if should_filter_archives and self.subarchives is not None and archive_name not in self.subarchives:
                    continue
                archive_path = posixpath.join(
                    # online/qtsdkrepository/linux_x64/desktop/qt5_5150/
                    os_target_folder,
                    # qt.qt5.5150.gcc_64/
                    packageupdate.name,
                    # 5.15.0-0-202005140804qtbase-Linux-RHEL_7_6-GCC-Linux-RHEL_7_6-X86_64.7z
                    packageupdate.full_version + archive,
                )
                archives_of_package.append(
                    QtPackage(
                        name=archive_name,
                        base_url=base_url,
                        archive_path=archive_path,
                        archive=archive,
                        archive_install_path=archive_install_path,
                        package_desc=packageupdate.description,
                        pkg_update_name=packageupdate.name,
                        module=module,
                    )
                )
            for qt_package in archives_of_package:
                qt_package.archives_of_package = len(archives_of_package)
            self.archives.extend(archives_of_package)

    def _module_of(self, packageupdate: PackageUpdate, target_packages: ModuleToPackage) -> str:
        """Returns the add-on module that a package is, as `--modules` and `list-qt --modules`
        name it, and an empty name for Qt itself. An extension is named without its version,
        qtpdf and not qtpdf@6.12.1, however it was asked for. With `--modules all` nobody named
        the module, so its name is read from the package's: qtmultimedia from
        qt.qt6.6120.addons.qtmultimedia.linux_gcc_arm64, and qt3d.debug_information from
        qt.qt6.6120.addons.qt3d.debug_information.linux_gcc_arm64."""
        module = target_packages.module_of(packageupdate.effective_name)
        if module is not None:
            return "" if module == self._base_module_name() else module.split("@", 1)[0]
        if packageupdate.is_base_package():
            return ""
        words = packageupdate.effective_name.split(".")[:-1]
        if len(words) > 1 and words[0] == "extensions":
            return words[1]
        if self._version_str() in words:
            words = words[words.index(self._version_str()) + 1 :]
        if words and words[0] == "addons":
            words = words[1:]
        return ".".join(words)

    def _parse_update_xmls(self, update_xmls: list[UpdateXmls], target_packages: Optional[ModuleToPackage]) -> None:
        if not target_packages:
            target_packages = ModuleToPackage({})
        for update_xml in update_xmls:
            self._parse_update_xml(update_xml.target_folder, update_xml.xml_text, target_packages)
        self._check_all_found(target_packages)

    def _check_all_found(self, target_packages: ModuleToPackage) -> None:
        # if we have located every requested package, then target_packages will be empty
        if not self.all_extra and len(target_packages) > 0:
            message = f"The packages {target_packages} were not found while parsing XML of package information!"
            raise NoPackageFound(message, suggested_action=self.help_msg(list(target_packages.get_modules())))

    def help_msg(self, missing_modules: Optional[List[str]] = None) -> List[str]:
        _missing_modules: List[str] = missing_modules or []
        base_cmd = f"aqt list-qt {self.os_name} {self.target}"
        arch = f"Please use '{base_cmd} --arch {self.version}' to show architectures available."
        mods = f"Please use '{base_cmd} --modules {self.version} <arch>' to show modules available."
        has_base_pkg: bool = self._base_module_name() in _missing_modules
        has_non_base_pkg: bool = len(list(_missing_modules)) > 1 or not has_base_pkg
        messages = []
        if has_base_pkg:
            messages.append(arch)
        if has_non_base_pkg:
            messages.append(mods)
        return messages

    def get_packages(self) -> List[QtPackage]:
        """
         It returns an archive package list.

        :return package list
        :rtype: List[QtPackage]
        """
        return self.archives

    def get_target_config(self) -> TargetConfig:
        """Get target configuration

        :return: configured target and its version with arch
        :rtype: TargetConfig object
        """
        return TargetConfig(str(self.version), self.target, self.arch, self.os_name)


class SrcDocExamplesArchives(QtArchives):
    """Hold doc/src/example archive package list."""

    def __init__(
        self,
        flavor: str,
        os_name,
        target,
        version,
        base,
        subarchives=None,
        modules=None,
        all_extra=False,
        is_include_base_package: bool = True,
        timeout=(5, 5),
    ):
        self.flavor: str = flavor
        self.target = target
        self.os_name = os_name
        self.base = base
        self.logger = getLogger("aqt.archives")
        super(SrcDocExamplesArchives, self).__init__(
            os_name,
            target,
            version,
            arch=self.flavor,
            base=base,
            subarchives=subarchives,
            modules=modules,
            all_extra=all_extra,
            is_include_base_package=is_include_base_package,
            timeout=timeout,
        )

    def _arch_ext(self) -> str:
        return "_" + QtRepoProperty.sde_ext(self.version)

    def _base_module_name(self) -> str:
        """
        This is the name for the base Qt Src/Doc/Example module, whose PackageUpdate.Name
        property would be 'qt.123.examples' or 'qt.qt1.123.examples' for Qt 1.2.3 examples.
        """
        return self.flavor  # src | doc | examples

    def _module_name_suffix(self, module: str) -> str:
        return f"{self.flavor}.{module}"

    def get_target_config(self) -> TargetConfig:
        """Get target configuration.

        :return tuple of three parameter, "src_doc_examples", target and arch
        """
        return TargetConfig("src_doc_examples", self.target, self.arch, self.os_name)

    def _module_of(self, packageupdate: PackageUpdate, target_packages: ModuleToPackage) -> str:
        """Returns the add-on module name for a doc/examples/src package, or empty for the base."""
        module = target_packages.module_of(packageupdate.effective_name)
        if module is not None:
            return "" if module == self._base_module_name() else module
        if packageupdate.is_base_package():
            return ""
        words = packageupdate.effective_name.split(".")
        if self._version_str() in words:
            words = words[words.index(self._version_str()) + 1 :]
        if words and words[0] == self.flavor:
            words = words[1:]
        return ".".join(words)

    def _collect_extension_update_xmls(self, os_segment: str) -> List[UpdateXmls]:
        return []  # Extensions keep no src/doc/examples beside the main package here

    def should_filter_archives(self, package_name: str) -> bool:
        # Qt's sources are one package, and since Qt 6.12.1 one more for each module split off
        return self.flavor == "src" or super().should_filter_archives(package_name)

    def _takes_all_of_split_module_repos(self) -> bool:
        return self.flavor == "src" and self.is_include_base_package

    def _needs_split_module_repos(self, target_packages: ModuleToPackage) -> bool:
        return self._takes_all_of_split_module_repos() or super()._needs_split_module_repos(target_packages)

    def _get_archives(self):
        name = f"qt{self.version.major}_{self._version_str()}{self._arch_ext()}"
        self._get_archives_base(name)
        if self.flavor == "doc" and self.subarchives and self.is_include_base_package:
            found = {package.name for package in self.archives if not package.module}
            unknown = [archive for archive in self.subarchives if archive not in found]
            if unknown:
                raise CliInputError(
                    f"The documentation of Qt {self.version} has no archive named {', '.join(unknown)}.",
                    suggested_action=[f"Please use 'aqt list-doc {self.os_name} {self.version}' to show its archives."],
                )

    def help_msg(self, missing_modules: Optional[List[str]] = None) -> List[str]:
        _missing_modules: List[str] = missing_modules or []
        cmd_type = "example" if self.flavor == "examples" else self.flavor
        base_cmd = f"aqt list-{cmd_type} {self.os_name} {self.version}"
        mods = f"Please use '{base_cmd} --modules' to show modules available."
        has_non_base_pkg: bool = len(list(_missing_modules)) > 1
        messages = []
        if has_non_base_pkg:
            messages.append(mods)
        return messages


class ToolArchives(QtArchives):
    """Hold tool archive package list
    when installing mingw tool, argument would be
    ToolArchive(windows, desktop, mingw, 4.9.1-3)
    when installing ifw tool, argument would be
    ToolArchive(linux, desktop, ifw, "qt.tools.ifw.48")
    """

    def __init__(
        self,
        os_name: str,
        target: str,
        tool_name: str,
        base: str,
        arch: str = "",
        timeout: Tuple[float, float] = (5, 5),
    ):
        self.tool_name = tool_name
        self.os_name = os_name
        self.logger = getLogger("aqt.archives")
        super(ToolArchives, self).__init__(
            os_name=os_name,
            target=target,
            version_str="0.0.1",  # dummy value
            arch=arch,
            base=base,
            timeout=timeout,
        )

    def __str__(self):
        return f"ToolArchives(tool_name={self.tool_name}, version={self.version}, arch={self.arch})"

    def handle_missing_updates_xml(self, e: ArchiveDownloadError):
        msg = f"Failed to locate XML data for the tool '{self.tool_name}'."
        help_msg = f"Please use 'aqt list-tool {self.os_name} {self.target}' to show tools available."
        raise ArchiveListError(msg, suggested_action=[help_msg]) from e

    def _get_archives(self):
        os_segment = self._resolve_os_segment()
        os_target_folder = self._main_repo_folder(os_segment, self.tool_name)

        update_xml_url = posixpath.join(os_target_folder, "Updates.xml")
        try:
            update_xml_text = self._download_update_xml(update_xml_url)
        except ArchiveDownloadError as e:
            if self.tool_name == "tools_ifw":
                message = f"The package '{self.tool_name}' contains no downloadable archives for variant '{self.arch}'!"
                raise NoPackageFound(message, suggested_action=self.help_msg()) from e
            raise

        update_xmls = [UpdateXmls(os_target_folder, update_xml_text)]
        self._parse_update_xmls(update_xmls, None)

    def _main_repo_folder(self, os_segment: str, name: str) -> str:
        """Build the main repository folder path for Updates.xml."""
        # For IFW, variants live under 'ifw/<variant>'. The variant 'tools_ifw47' still
        # resides in the legacy place '.../desktop/tools_ifw' but we don't use it any
        # more. Unspecified version won't go here and won't fall back to any version,
        # but will include all versions.
        if name == "tools_ifw":
            ifw_version = self.arch.replace("qt.tools.ifw.", "tools_ifw_")
            os_target_folder = posixpath.join("online/qtsdkrepository", os_segment, "ifw", ifw_version)
        else:
            os_target_folder = posixpath.join("online/qtsdkrepository", os_segment, self.target, name)
        return os_target_folder

    def _parse_update_xml(self, os_target_folder: str, update_xml_text: str, *ignored: Any) -> None:
        update_xml = Updates.fromstring(self.base, update_xml_text)
        self._append_tool_update(os_target_folder, update_xml, self.arch)

    def help_msg(self, *args) -> List[str]:
        return [f"Please use 'aqt list-tool {self.os_name} {self.target} {self.tool_name}' to show tool variants available."]

    def get_target_config(self) -> TargetConfig:
        """Get target configuration.

        :return tuple of three parameter, "Tools", target and arch
        """
        return TargetConfig("Tools", self.target, self.arch, self.os_name)

    def _append_tool_update(self, os_target_folder, update_xml, target):
        packageupdate = update_xml.get(target)
        if packageupdate is None:
            message = f"The package '{self.arch}' was not found while parsing XML of package information!"
            raise NoPackageFound(message, suggested_action=self.help_msg())
        name = packageupdate.name
        named_version = packageupdate.full_version
        package_desc = packageupdate.description
        downloadable_archives = packageupdate.downloadable_archives
        archive_install_paths = packageupdate.archive_install_paths
        if not downloadable_archives:
            message = f"The package '{self.arch}' contains no downloadable archives!"
            raise NoPackageFound(message)
        for archive, archive_install_path in zip_longest(downloadable_archives, archive_install_paths, fillvalue=""):
            archive_path = posixpath.join(
                # online/qtsdkrepository/linux_x64/ifw/tools_ifw_47/
                os_target_folder,
                # qt.tools.ifw.47/
                name,
                # 4.7.0-0-202402231255ifw-linux-x64.7z
                f"{named_version}{archive}",
            )
            self.archives.append(
                QtPackage(
                    name=name,
                    base_url=self.base,
                    archive_path=archive_path,
                    archive=archive,
                    archive_install_path=archive_install_path,
                    package_desc=package_desc,
                    pkg_update_name=name,  # Redundant
                )
            )


class QtCreatorArchives:
    """Resolve prebuilt Qt Creator archives from download.qt.io official_releases or archive."""

    PLATFORMS: Dict[str, str] = {
        "mac": "mac_x64",
        "linux": "linux_x64",
        "linux_arm64": "linux_arm64",
        "windows": "windows_x64",
        "windows_arm64": "windows_arm64",
    }
    ROOTS: Tuple[str, ...] = ("official_releases/qtcreator", "archive/qtcreator")
    WINDOWS_ADDONS: Tuple[str, ...] = ("qtcreatorcdbext.7z", "wininterrupt.7z")

    def __init__(
        self,
        os_name: str,
        version_str: str,
        base: str,
        timeout: Tuple[float, float] = (5, 5),
    ):
        if os_name not in self.PLATFORMS:
            raise CliInputError(f"Unsupported host '{os_name}' for Qt Creator.")
        self.os_name = os_name
        self.platform_dir = self.PLATFORMS[os_name]
        self.version = Version(version_str)
        self.base = base
        self.timeout = timeout
        self.logger = getLogger("aqt.archives")
        self.archives: List[QtPackage] = []
        self._get_archives()

    @staticmethod
    def _list_subdirs(html: str) -> List[str]:
        soup = BeautifulSoup(html, "html.parser")
        subdirs: List[str] = []
        for link in soup.find_all("a", href=True):
            href = str(link["href"])
            parsed = urlparse(href)
            if parsed.scheme or parsed.netloc or not parsed.path.endswith("/"):
                continue
            name = posixpath.normpath(parsed.path)
            if "/" in name or name in (".", ".."):
                continue
            subdirs.append(name)
        return subdirs

    @classmethod
    def list_versions(
        cls,
        base: str,
        timeout: Tuple[float, float] = (5, 5),
        include_archive: bool = False,
    ) -> List[Version]:
        roots = cls.ROOTS if include_archive else (cls.ROOTS[0],)
        series_urls: List[str] = []
        for root in roots:
            root_url = posixpath.join(base, root) + "/"
            html = getUrl(root_url, timeout)
            for subdir in cls._list_subdirs(html):
                if re.fullmatch(r"\d+\.\d+", subdir):
                    series_urls.append(posixpath.join(base, root, subdir) + "/")

        def fetch_series(url: str) -> List[Version]:
            found: List[Version] = []
            try:
                series_html = getUrl(url, timeout)
            except ArchiveDownloadError:
                return found
            for entry in cls._list_subdirs(series_html):
                if re.fullmatch(r"\d+\.\d+\.\d+", entry):
                    found.append(Version(entry))
            return found

        versions: Set[Version] = set()
        if series_urls:
            with ThreadPoolExecutor(max_workers=min(8, len(series_urls))) as pool:
                for batch in pool.map(fetch_series, series_urls):
                    versions.update(batch)
        return sorted(versions)

    def _get_archives(self) -> None:
        series = f"{self.version.major}.{self.version.minor}"
        found_dir: Optional[str] = None
        available: Set[str] = set()
        for root in self.ROOTS:
            rel_dir = posixpath.join(root, series, str(self.version), "installer_source", self.platform_dir)
            url = posixpath.join(self.base, rel_dir) + "/"
            try:
                html = getUrl(url, self.timeout)
            except ArchiveDownloadError:
                continue
            soup = BeautifulSoup(html, "html.parser")
            available = {
                posixpath.basename(href)
                for link in soup.find_all("a", href=True)
                if (href := str(link["href"])).endswith(".7z")
            }
            found_dir = rel_dir
            break

        if found_dir is None:
            raise ArchiveListError(
                f"Failed to locate Qt Creator {self.version} for {self.os_name} ({self.platform_dir}) "
                "under official_releases/qtcreator or archive/qtcreator."
            )

        if self.os_name == "mac":
            main_archive = (
                "qtcreator-signed.7z"
                if "qtcreator-signed.7z" in available
                else ("qtcreator.7z" if "qtcreator.7z" in available else None)
            )
        else:
            main_archive = "qtcreator.7z" if "qtcreator.7z" in available else None

        if main_archive is None:
            raise ArchiveListError(
                f"Qt Creator {self.version} has no prebuilt Qt Creator archive for {self.os_name} ({self.platform_dir}) "
                f"at '{found_dir}'."
            )

        selected: List[str] = [main_archive]
        if self.os_name in ("windows", "windows_arm64"):
            for addon in self.WINDOWS_ADDONS:
                if addon in available:
                    selected.append(addon)

        for archive in selected:
            archive_path = posixpath.join(found_dir, archive)
            self.archives.append(
                QtPackage(
                    name=f"qtcreator-{self.version}",
                    base_url=self.base,
                    archive_path=archive_path,
                    archive=archive,
                    archive_install_path="",
                    package_desc=f"Qt Creator {self.version} ({self.platform_dir})",
                    pkg_update_name=f"qtcreator.{self.version}.{self.platform_dir}",
                    version=self.version,
                )
            )

    def get_packages(self) -> List[QtPackage]:
        return self.archives
