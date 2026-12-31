#!/usr/bin/env python
#
# Copyright (C) 2026 Ömer Göktaş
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
"""
What aqt installed into a folder, archive by archive.

Each archive has a record in the folder's `.aqtinstall`, a JSON file, and beside it the list of
every file, link and folder it brought, one a line, a folder with a slash at its end. The record
says that the archive is unfinished from before its first file is unpacked until its last one is,
and again from before its first file is removed until its last one is gone. So whatever stops aqt,
the next run finds in the unfinished records what to clear away.
"""

import hashlib
import json
import os
import shutil
import stat
from collections import Counter
from contextlib import contextmanager, suppress
from logging import getLogger
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Mapping, Optional, Set, Tuple

from aqt.archives import QtPackage
from aqt.exceptions import DISK_IS_FULL, CliInputError, DiskAccessNotPermitted, UpdaterError
from aqt.helper import RECORDS_FOLDER, UNFINISHED_FILE, replace_file
from aqt.lock import holds
from aqt.updater import Updater

# What a record may say is unfinished. A build goes with its whole folder, since files such as
# qt.conf, which aqt makes itself, are on no archive's list.
INSTALL, REMOVAL, REMOVAL_OF_BUILD = "install", "removal", "removal of the build"


def lock_of(output_dir: str) -> Path:
    """Returns the file whose lock lets one run of aqt at a time work in `output_dir`."""
    return Path(output_dir, RECORDS_FOLDER, "lock")


def _any_length(path: str) -> str:
    """Returns the path as Windows takes it whatever its length, and as py7zr unpacks to it."""
    if os.name != "nt" or path.startswith("\\\\?\\"):
        return path
    path = os.path.abspath(path)
    return "\\\\?\\UNC" + path[1:] if path.startswith("\\\\") else "\\\\?\\" + path


def _write_whole(file: Path, text: str) -> None:
    unfinished = file.with_name(file.name + UNFINISHED_FILE)
    try:
        unfinished.write_text(text, encoding="utf-8")
        replace_file(unfinished, file)
    except BaseException:
        with suppress(OSError):
            unfinished.unlink(missing_ok=True)
        raise


@contextmanager
def _despite_a_full_disk() -> Iterator[None]:
    """Goes on where a disk is too full for a note, since a removal is what frees it."""
    try:
        yield
    except OSError as e:
        if e.errno not in DISK_IS_FULL:
            raise


class Record:
    """The record of one archive in the output folder `output_dir`."""

    def __init__(self, output_dir: str, file: Path) -> None:
        self.output_dir = os.path.abspath(output_dir)
        self.file = file
        self.facts = self._read()

    @classmethod
    def of(cls, output_dir: str, qt_package: QtPackage) -> "Record":
        digest = hashlib.sha256(qt_package.archive_path.encode("utf-8")).hexdigest()[:16]
        return cls(output_dir, Path(output_dir, RECORDS_FOLDER, f"{qt_package.archive}.{digest}.json"))

    def _read(self) -> Dict[str, Any]:
        try:
            facts = json.loads(self.file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return facts if isinstance(facts, dict) else {}

    @property
    def list_of_files(self) -> Path:
        return self.file.with_suffix(".files")

    @property
    def unfinished(self) -> str:
        """INSTALL, REMOVAL or REMOVAL_OF_BUILD when a run was stopped in the middle of it, else nothing."""
        return str(self.facts.get("unfinished", ""))

    @property
    def qt(self) -> str:
        """The folder of the Qt build the archive is part of, such as 6.12.0/gcc_arm64."""
        return str(self.facts.get("qt", ""))

    @property
    def module(self) -> str:
        """The add-on module the archive is part of, and nothing for Qt itself."""
        return str(self.facts.get("module", ""))

    @property
    def name(self) -> str:
        """The name that takes the archive: its module's, or its own as `--archives` names it, such as qtsvg."""
        archive = self.file.name.rsplit(".", maxsplit=2)[0]
        return self.module or archive.split("-", maxsplit=1)[0]

    @property
    def is_of_qt_itself(self) -> bool:
        return bool(self.qt) and not self.module

    @property
    def archives_of_package(self) -> int:
        """The number of archives that the archive's package had when it was installed."""
        try:
            return int(self.facts.get("archives_of_package", 0))
        except (TypeError, ValueError, OverflowError):
            return 0

    @property
    def taken_out(self) -> Dict[str, int]:
        """The parts of the package that uninstall-qt took out since, by name, each with the number of its archives."""
        taken_out = self.facts.get("taken_out")
        if not isinstance(taken_out, dict):
            return {}
        return {name: archives for name, archives in taken_out.items() if isinstance(archives, int)}

    @property
    def folder(self) -> str:
        """The folder that everything the archive brought lies in: its Qt build's, else the output folder."""
        return os.path.normpath(os.path.join(self.output_dir, self.qt))

    @property
    def shared(self) -> Tuple[str, str]:
        """What the archive brought for every build of a Qt version, and that version, such as
        ("Docs", "6.12.0") or ("Examples", "6.12.0"), and nothing for any other archive."""
        for path in self.paths()[:3]:
            folder, *rest = os.path.relpath(path, self.output_dir).split(os.sep)
            if folder in ("Docs", "Examples") and rest and rest[0].startswith("Qt-"):
                return folder, rest[0][len("Qt-") :]
        return "", ""

    def paths(self) -> List[str]:
        """Returns the path of everything the archive brought, a folder's with a slash at its end."""
        unpacked_to = os.path.join(self.output_dir, str(self.facts.get("into", "")))
        try:
            # Not splitlines(), which ends a line at a few more characters that a name may hold
            names = self.list_of_files.read_text(encoding="utf-8").split("\n")
        except (FileNotFoundError, UnicodeDecodeError):
            return []
        return [os.path.normpath(os.path.join(unpacked_to, name)) + name[len(name.rstrip("/")) :] for name in names if name]

    def is_whole(self) -> bool:
        """Tells whether everything the archive brought is there. Where a link leads is not looked at."""
        if not self.facts or self.unfinished:
            return False
        paths = self.paths()
        return bool(paths) and all(os.path.lexists(_any_length(path.rstrip("/"))) for path in paths)

    def begin(self, qt_package: QtPackage, names: Iterable[str]) -> None:
        """Notes that the archive is about to be unpacked and what it brings, and clears away what
        an earlier run left in its place."""
        self.facts = {
            "archive": qt_package.archive_path,
            "package": qt_package.pkg_update_name,
            "archives_of_package": qt_package.archives_of_package,
            "qt": qt_package.qt_folder,
            "module": qt_package.module,
            "into": qt_package.archive_install_path,
        }
        self.file.parent.mkdir(parents=True, exist_ok=True)
        self.mark(INSTALL)
        _write_whole(self.list_of_files, "".join(f"{name}\n" for name in names if "\n" not in name and "\r" not in name))
        within = _Within(self.folder)
        for path in self.paths():
            if not path.endswith("/") and within.holds(path):
                _remove_file(path)

    def finish(self) -> None:
        del self.facts["unfinished"]
        self.write()

    def mark(self, unfinished: str) -> None:
        self.facts["unfinished"] = unfinished
        self.write()

    def write(self) -> None:
        _write_whole(self.file, json.dumps(self.facts, indent=1))

    def forget(self) -> None:
        self.list_of_files.unlink(missing_ok=True)
        self.file.unlink(missing_ok=True)


class _Within:
    """Tells which paths lie in a folder itself, and not behind a link in it that leads out of it."""

    def __init__(self, folder: str) -> None:
        self.folder = os.path.join(os.path.abspath(folder), "")
        self._real = self._real_folder(self.folder)
        self._parents: Dict[str, bool] = {}

    @staticmethod
    def _real_folder(folder: str) -> str:
        return os.path.join(os.path.realpath(_any_length(folder)), "")

    def holds(self, path: str) -> bool:
        if not path.startswith(self.folder):
            return False
        parent = os.path.dirname(path)
        if parent not in self._parents:
            self._parents[parent] = self._real_folder(parent).startswith(self._real)
        return self._parents[parent]


def _remove_file(path: str) -> None:
    """Removes a file or a link where there is one. Windows refuses to remove a read-only file as
    it is, so there the file is made writable first."""
    path = _any_length(path)
    if not os.path.islink(path) and not os.path.isfile(path):
        return
    try:
        os.unlink(path)
    except PermissionError:
        if os.name != "nt" or os.path.islink(path):
            raise
        os.chmod(path, stat.S_IWRITE)
        os.unlink(path)


def _remove_folder(path: str) -> None:
    """Removes a folder with all it holds, on Windows its read-only files too."""

    def remove_read_only(remove: Any, failed: str, error: Any) -> None:
        if os.path.islink(failed) or not os.path.isfile(failed):
            raise error if isinstance(error, BaseException) else error[1]
        os.chmod(failed, stat.S_IWRITE)
        remove(failed)

    if os.name != "nt":
        shutil.rmtree(path)
    else:
        shutil.rmtree(_any_length(path), onexc=remove_read_only)


def _remove_empty(folder: str) -> None:
    if not os.path.islink(folder):
        with suppress(OSError):  # It holds something else, or is gone
            os.rmdir(_any_length(folder))


def all_records(output_dir: str) -> List[Record]:
    records = [Record(output_dir, file) for file in sorted(Path(output_dir, RECORDS_FOLDER).glob("*.json"))]
    return [record for record in records if record.facts]


def installed_qt(output_dir: str) -> Dict[str, Dict[str, bool]]:
    """Returns the Qt builds that aqt installed into `output_dir`, each by its folder there, such
    as 6.12.0/gcc_arm64. A build has its parts by name, Qt itself under the empty name and every
    add-on module under its own, and for each part whether it is there in full. A part that has no
    record at all is not among them. Nothing is asked of a server."""
    parts: Dict[str, Dict[str, List[Record]]] = {}
    for record in all_records(output_dir):
        if record.qt:
            parts.setdefault(record.qt, {}).setdefault(record.module, []).append(record)

    def is_there(records: List[Record]) -> bool:
        taken_out = {name: archives for record in records for name, archives in record.taken_out.items()}
        for record in records:
            taken_out.pop(record.name, None)  # It was installed again
        needed = max(record.archives_of_package for record in records) - sum(taken_out.values())
        return len(records) >= needed and all(record.is_whole() for record in records)

    return {qt: {module: is_there(records) for module, records in modules.items()} for qt, modules in parts.items()}


def keep_builds_of(output_dir: str, packages: Iterable[QtPackage]) -> None:
    """
    Makes a removal that failed spare what is about to be installed. Such a removal of a whole Qt
    build takes the build's folder when a later run ends it, and with it what was installed there
    since. For the builds of `packages`, it takes from now on only the files of the archives that
    are not installed again.
    """
    builds = {qt_package.qt_folder for qt_package in packages}
    for record in all_records(output_dir):
        if record.unfinished == REMOVAL_OF_BUILD and record.qt in builds:
            record.mark(REMOVAL)


def clear_unfinished(output_dir: str) -> None:
    """
    Clears away what stopped runs left unfinished in `output_dir`: the files of an archive whose
    install was stopped, and the rest of one whose removal was. What cannot be removed now, such as
    a file that a program has open, stays for a later run.

    Does nothing unless this process holds the folder's lock, since another run may be at work there.
    """
    if not holds(lock_of(output_dir)):
        return
    for leftover in Path(output_dir, RECORDS_FOLDER).glob(f"*{UNFINISHED_FILE}"):
        with suppress(OSError):
            if leftover.is_dir():
                _remove_folder(str(leftover))
            else:
                leftover.unlink()
    unfinished = [record for record in all_records(output_dir) if record.unfinished]
    if not unfinished:
        return
    logger = getLogger("aqt.records")
    names = ", ".join(sorted({record.name for record in unfinished}))
    logger.info(f"Clearing away what a stopped run left unfinished in {output_dir}: {names}")
    try:
        _clear_away(output_dir, unfinished)
    except DiskAccessNotPermitted as e:
        logger.warning(f"{e}\nIt stays for now, and the next run of aqt there tries again.")


def _clear_away(output_dir: str, unfinished: List[Record]) -> None:
    """Removes what the archives brought, with their records. A file or folder that another,
    finished archive brought too stays, and so does what lies behind a link that leads out of
    `output_dir`. Once the documentation or the examples of a Qt version are gone, its builds are
    pointed back at their own folders, before the last record goes."""
    failures: List[DiskAccessNotPermitted] = []

    @contextmanager
    def attempt(what: str) -> Iterator[None]:
        try:
            yield
        except OSError as e:
            failures.append(DiskAccessNotPermitted.naming_the_file(f"Failed to remove {what}", e))
        except UpdaterError as e:
            failures.append(DiskAccessNotPermitted(f"Failed to remove {what}: {e}", suggested_action=e.suggested_action))

    records = all_records(output_dir)
    builds = {record.folder for record in unfinished if record.unfinished == REMOVAL_OF_BUILD}
    for folder in sorted(builds):
        with attempt(f"Qt from {folder}"):
            if os.path.isdir(folder):
                _remove_folder(folder)
            _remove_empty(os.path.dirname(folder))
            for record in records:
                if record.folder == folder:
                    record.forget()

    # On a full disk, a record at hand could not be marked unfinished
    at_hand = {record.file for record in unfinished}
    finished = [record for record in records if not record.unfinished and record.file not in at_hand]
    staying = {path.rstrip("/") for record in finished for path in record.paths()}
    shared: Dict[str, List[Record]] = {}
    for record in unfinished:
        if record.folder not in builds:
            with attempt(f"{record.name} from {record.folder}"):
                version = record.shared[1]
                _remove_what_it_brought(record, staying)
                if version:
                    shared.setdefault(version, []).append(record)
                else:
                    record.forget()
    for version, removed in shared.items():
        with attempt(f"the way to the documentation and examples of Qt {version} from its builds"):
            Updater.update_doc_example_paths(Path(output_dir), version)
            for record in removed:
                record.forget()
    if failures:
        raise DiskAccessNotPermitted(
            "\n".join(str(failure) for failure in failures),
            suggested_action=list(dict.fromkeys(action for failure in failures for action in failure.suggested_action)),
        )


def _remove_what_it_brought(record: Record, staying: Set[str]) -> None:
    within = _Within(record.folder)
    folders: Set[str] = set()
    for path in record.paths():
        is_folder = path.endswith("/")
        path = path.rstrip("/")
        if not within.holds(path) or path in staying:
            continue
        if not is_folder:
            _remove_file(path)
        folder = path if is_folder else os.path.dirname(path)
        while folder.startswith(os.path.join(record.output_dir, "")) and folder not in folders:
            folders.add(folder)
            folder = os.path.dirname(folder)
    # The longest path first, so a folder goes before the one that holds it
    for folder in sorted(folders - staying, key=len, reverse=True):
        _remove_empty(folder)


def _named(records: List[Record], names: Optional[List[str]], where: str) -> List[Record]:
    """Returns the records of the parts named, or all of them, and warns of a name that has none."""
    if names is None:
        return records
    # An extension is recorded without its version, however it was asked for
    wanted = {name.split("@", 1)[0] for name in names}
    if "" in wanted:
        raise CliInputError("A part to remove needs a name. To remove everything, leave --modules out.")
    for name in sorted(wanted - {record.name for record in records}):
        getLogger("aqt.records").warning(f"{name} is not recorded as installed in {where}; nothing to remove")
    return [record for record in records if record.name in wanted]


def _remove(output_dir: str, leaving: List[Record], staying: List[Record], unfinished: str, where: str) -> None:
    for record in staying:
        if not record.unfinished and not record.list_of_files.is_file():
            raise CliInputError(
                f"The record '{record.file}' has no list of its files, so aqt cannot tell which files "
                "it shares with what is to be removed. Install that part again, and then remove the other."
            )
    for record in leaving:
        with _despite_a_full_disk():
            record.mark(unfinished)
    _clear_away(output_dir, leaving)
    what = "Qt" if unfinished == REMOVAL_OF_BUILD else ", ".join(sorted({record.name for record in leaving}))
    getLogger("aqt.records").info(f"Removed {what} from {where}")


def uninstall_qt(output_dir: str, qt_folder: str, names: Optional[List[str]] = None) -> None:
    """Removes the Qt build that aqt installed into `qt_folder` of `output_dir`, such as
    6.12.0/gcc_arm64, or only the parts named: add-on modules, and parts of Qt itself such as
    qtsvg. When the last part of Qt itself goes, the whole build does. An empty list removes
    nothing. Nothing is asked of a server."""
    records = [record for record in all_records(output_dir) if record.qt == qt_folder]
    if not records:
        raise CliInputError(
            f"No Qt in '{qt_folder}' is recorded in '{Path(output_dir, RECORDS_FOLDER)}'. "
            "aqt removes only what it installed itself."
        )
    qt_path = os.path.normpath(os.path.join(output_dir, qt_folder))
    if os.path.islink(qt_path):
        raise CliInputError(f"'{qt_path}' is a link to a folder. Remove the Qt it points to yourself.")
    leaving = _named(records, names, qt_path)
    staying = [record for record in records if record not in leaving]
    # What a stopped run left unfinished is about to go too
    qt_itself_staying = [record for record in staying if record.is_of_qt_itself and not record.unfinished]
    takes_of_qt_itself = any(record.is_of_qt_itself for record in leaving)
    if names is None or (takes_of_qt_itself and not qt_itself_staying and not _has_unrecorded_qt(qt_path, records)):
        _remove(output_dir, records, [], REMOVAL_OF_BUILD, qt_path)
    elif leaving:
        parts = Counter(record.name for record in leaving if record.is_of_qt_itself)
        is_noted = _note_parts_taken_out(qt_itself_staying, parts)
        _remove(output_dir, leaving, staying, REMOVAL, qt_path)
        if not is_noted:  # The disk was full, and has room now
            _note_parts_taken_out(qt_itself_staying, parts)


def _note_parts_taken_out(staying: List[Record], parts: Mapping[str, int]) -> bool:
    """Notes in the records of what stays of Qt itself which parts go, by name with the number of
    their archives, so that the Qt counts as whole without them. While such a part has a record
    itself, the note has no effect. Returns whether the disk had room for it."""
    is_noted = False
    with _despite_a_full_disk():
        for record in staying if parts else []:
            earlier = record.taken_out
            record.facts["taken_out"] = earlier | {name: max(parts[name], earlier.get(name, 0)) for name in parts}
            record.write()
        is_noted = True
    return is_noted


def _has_unrecorded_qt(qt_path: str, records: List[Record]) -> bool:
    """Tells whether Qt itself came from somewhere else, such as Qt's own installer, and only
    some parts beside it from aqt."""
    return os.path.isfile(os.path.join(qt_path, "mkspecs", "qconfig.pri")) and not any(
        record.name == "qtbase" for record in records
    )


def uninstall_docs(output_dir: str, qt_version: str, names: Optional[List[str]] = None) -> None:
    """Removes the documentation of a Qt version that aqt installed into `output_dir`, or only that
    of the modules named, Qt's own such as qtcore and add-ons alike."""
    records = [record for record in all_records(output_dir) if record.shared == ("Docs", qt_version)]
    if not records:
        raise CliInputError(
            f"No documentation of Qt {qt_version} is recorded in '{Path(output_dir, RECORDS_FOLDER)}'. "
            "aqt removes only what it installed itself."
        )
    where = os.path.abspath(os.path.join(output_dir, "Docs", f"Qt-{qt_version}"))
    if not _Within(output_dir).holds(os.path.join(where, "a file")):
        raise CliInputError(f"'{where}' lies behind a link to another folder. Remove the documentation there yourself.")
    leaving = _named(records, names, where)
    if leaving:
        _remove(output_dir, leaving, [record for record in records if record not in leaving], REMOVAL, where)
