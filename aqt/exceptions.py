#!/usr/bin/env python3
#
# Copyright (C) 2019-2026 Hiroshi Miura <miurahr@linux.com>
#               2021-2023 David Dalcino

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
import errno
from typing import Any, List, Optional

DOCS_CONFIG = "https://aqtinstall.readthedocs.io/en/stable/configuration.html#configuration"


class AqtException(Exception):
    def __init__(
        self, *args, suggested_action: Optional[List[str]] = None, should_show_help: bool = False, **kwargs: Any
    ) -> None:
        self.suggested_action: List[str] = suggested_action or []
        self.should_show_help: bool = should_show_help or False
        super(AqtException, self).__init__(*args, **kwargs)

    def __format__(self, format_spec: str) -> str:
        base_msg = "{}".format(super(AqtException, self).__format__(format_spec))
        if not self.suggested_action:
            return base_msg
        return f"{base_msg}\n{self._format_suggested_follow_up()}"

    def _format_suggested_follow_up(self) -> str:
        return ("=" * 30 + "Suggested follow-up:" + "=" * 30 + "\n") + "\n".join(
            ["* " + suggestion for suggestion in self.suggested_action]
        )

    def append_suggested_follow_up(self, suggestions: List[str]) -> None:
        self.suggested_action.extend(suggestions)


class ArchiveDownloadError(AqtException):
    pass


class FileNotOnServer(ArchiveDownloadError):
    """
    Qt's own server answered that it has no such file, with 404 or 410, so the file does not exist.

    Nothing else says so: a mirror may lack a file for now, and a server may fail. Those are an
    ArchiveConnectionError, which names the server and its answer.
    """


class ArchiveChecksumError(ArchiveDownloadError):
    pass


class ChecksumDownloadFailure(ArchiveDownloadError):
    def __init__(self, *args, suggested_action: Optional[List[str]] = None, **kwargs) -> None:
        if suggested_action is None:
            suggested_action = []
        suggested_action.extend(
            [
                "Check your internet connection",
                "If this Qt version was released very recently, try again later: "
                "its checksums may not be on Qt's server yet",
                "Consider modifying `requests.max_retries_to_retrieve_hash` in settings.ini",
                f"Consider modifying `mirrors.trusted_mirrors` in settings.ini (see {DOCS_CONFIG})",
            ]
        )
        super(ChecksumDownloadFailure, self).__init__(
            *args, suggested_action=suggested_action, should_show_help=True, **kwargs
        )


class ChecksumNotOnServer(ChecksumDownloadFailure, FileNotOnServer):
    """Qt's own server has no checksum for the file, as for a file that does not exist."""


class MissingChecksumError(AqtException):
    """
    A file exists on the server, but its checksum could not be downloaded, so the file cannot be
    checked, and nothing allowed using it unchecked.

    It is no ArchiveDownloadError on purpose: callers read an ArchiveDownloadError as a file that
    does not exist, and would report this one as an unknown Qt version or tool.
    """

    def __init__(self, *args, suggested_action: Optional[List[str]] = None, **kwargs) -> None:
        if suggested_action is None:
            suggested_action = []
        suggested_action.extend(
            [
                "Check your internet connection",
                "If this Qt version was released very recently, try again later: "
                "its checksums may not be on Qt's server yet",
                f"Consider modifying `mirrors.trusted_mirrors` in settings.ini (see {DOCS_CONFIG})",
                "If you trust the server, --UNSAFE-allow-missing-hash uses such a file without a check",
            ]
        )
        super(MissingChecksumError, self).__init__(*args, suggested_action=suggested_action, **kwargs)


class ArchiveConnectionError(AqtException):
    """A server could not be reached, or did not deliver the file, so another one may."""


class ArchiveListError(AqtException):
    pass


class NoPackageFound(AqtException):
    pass


class EmptyMetadata(AqtException):
    pass


class CliInputError(AqtException):
    pass


class CliKeyboardInterrupt(AqtException):
    pass


class ArchiveExtractionError(AqtException):
    pass


class UpdaterError(AqtException):
    pass


class OutOfMemory(AqtException):
    pass


class WorkerDied(AqtException):
    pass


# How a system says that a disk, or the user's share of it, is full
DISK_IS_FULL = (errno.ENOSPC, errno.EDQUOT)


class OutOfDiskSpace(AqtException):
    pass


class FileInUseError(PermissionError):
    """A file that another program holds open on Windows, which stays this type on its way from a worker."""


class DiskAccessNotPermitted(AqtException):
    @classmethod
    def naming_the_file(
        cls, message: str, error: OSError, suggested_action: Optional[List[str]] = None
    ) -> "DiskAccessNotPermitted":
        """Returns the error with `message`, followed by why the system refused and the file it
        refused. On Windows a file that another program holds open says so in plain words."""
        actions = list(suggested_action or [])
        # Windows' ERROR_SHARING_VIOLATION
        if isinstance(error, FileInUseError) or getattr(error, "winerror", None) == 32:
            reason = "The file is in use by another program"
            actions.insert(0, "Close the program that uses the file, such as a running Qt app or Qt Creator.")
        else:
            reason = error.strerror or str(error)
        if error.filename:
            reason = f"{reason}: '{error.filename}'" if reason else f"'{error.filename}'"
        return cls(f"{message}: {reason}" if reason else message, suggested_action=actions)
