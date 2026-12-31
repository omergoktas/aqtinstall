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
import errno
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from itertools import count
from logging import getLogger
from multiprocessing import reduction
from pathlib import Path
from threading import local
from typing import Any, Dict, Iterator, List, Optional, Sequence

from aqt.exceptions import DISK_IS_FULL, DiskAccessNotPermitted

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes
else:
    import fcntl


class FolderLock:
    """
    Lets one run of aqt at a time work in a folder, by a lock on a file in it, which stays there.

    A worker process that gets the lock as an argument of `multiprocessing.Process` holds it too,
    so it is free only when the last worker has ended, even when the main process was killed.
    """

    def __init__(self, file: Path) -> None:
        self.file = file
        self._handle: Optional[int] = None

    def take(self) -> None:
        """Waits for the lock and takes it."""
        try:
            self.file.parent.mkdir(parents=True, exist_ok=True)
            self._take()
        except OSError as e:
            if e.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
                raise DiskAccessNotPermitted.naming_the_file(
                    f"Failed to write to {self.file.parent}",
                    e,
                    ["Check that the folder is writable and does not hold files owned by another user."],
                ) from e
            raise

    def _say_waiting(self) -> None:
        getLogger("aqt.lock").info(f"Waiting for another aqt to finish, which holds {self.file}")

    def __setstate__(self, state: Dict[str, Any]) -> None:
        self.file = state["file"]
        self._handle = state["handle"].detach()

    if sys.platform == "win32":
        _ACCESS = 0xC0000000  # GENERIC_READ | GENERIC_WRITE

        def _take(self) -> None:
            create_file = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
            create_file.restype = wintypes.HANDLE
            create_file.argtypes = [
                wintypes.LPCWSTR,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.LPVOID,
                wintypes.DWORD,
                wintypes.DWORD,
                wintypes.HANDLE,
            ]
            no_sharing, open_or_create, normal = 0, 4, 0x80
            for attempt in count():
                handle = create_file(str(self.file), self._ACCESS, no_sharing, None, open_or_create, normal, None)
                if handle != wintypes.HANDLE(-1).value:
                    self._handle = handle
                    break
                error = ctypes.get_last_error()
                if error != 32:  # ERROR_SHARING_VIOLATION
                    raise OSError(None, ctypes.FormatError(error), str(self.file), error)
                if attempt == 1:  # The first time it may be a virus scanner that has the file open
                    self._say_waiting()
                # Windows has no call that waits for a file
                time.sleep(0.1)

        def release(self) -> None:
            if self._handle is not None:
                ctypes.WinDLL("kernel32").CloseHandle(wintypes.HANDLE(self._handle))
                self._handle = None

        def __getstate__(self) -> Dict[str, Any]:
            assert self._handle is not None
            return {"file": self.file, "handle": reduction.DupHandle(self._handle, self._ACCESS)}

    else:

        def _take(self) -> None:
            try:
                handle = os.open(self.file, os.O_RDWR | os.O_CREAT, 0o666)
            except PermissionError:
                if not os.access(self.file.parent, os.W_OK):
                    raise
                # Another user's file in a folder that both use, which can be locked all the same
                handle = os.open(self.file, os.O_RDONLY)
            try:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    self._say_waiting()
                    fcntl.flock(handle, fcntl.LOCK_EX)
            except BaseException:
                os.close(handle)
                raise
            self._handle = handle

        def release(self) -> None:
            if self._handle is not None:
                os.close(self._handle)
                self._handle = None

        def __getstate__(self) -> Dict[str, Any]:
            assert self._handle is not None
            return {"file": self.file, "handle": reduction.DupFd(self._handle)}


class _Held(local):
    """The locks that a thread holds. Another thread of the process waits for them as another process does."""

    def __init__(self) -> None:
        self.locks: List[FolderLock] = []
        # The files that no lock could be taken on, in a run that goes on without
        self.gone_without: List[Path] = []


_held = _Held()


def _real(file: Path) -> Path:
    return Path(os.path.realpath(file.parent), file.name)


def holds(file: Path) -> bool:
    """Tells whether this run holds the lock on `file`."""
    return any(lock.file == _real(file) for lock in _held.locks)


def locks_held() -> List[FolderLock]:
    """Returns the locks that this run holds."""
    return list(_held.locks)


def hold_with_the_main_process(locks: Sequence[FolderLock]) -> None:
    """Notes in a worker process the locks it was started with."""
    _held.locks.extend(locks)


@contextmanager
def only_run_in(file: Path) -> Iterator[None]:
    """
    Holds the lock on `file` for as long as the context lasts, so that no other run of aqt works
    in the file's folder. A lock that this run holds already is not taken again.
    """
    if holds(file) or _real(file) in _held.gone_without:
        yield
        return
    lock = FolderLock(_real(file))
    try:
        lock.take()
    except OSError as e:
        # The file system knows no locks, or is so full that it takes no file, which a removal is to change
        if e.errno not in (errno.ENOLCK, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS, *DISK_IS_FULL):
            raise
        getLogger("aqt.lock").warning(
            f"No lock could be taken in {file.parent} ({e.strerror}), so two runs of aqt there may disturb each other, "
            "and what a stopped run left unfinished there stays."
        )
        _held.gone_without.append(lock.file)
        try:
            yield
        finally:
            _held.gone_without.remove(lock.file)
        return
    _held.locks.append(lock)
    try:
        yield
    finally:
        _held.locks.remove(lock)
        lock.release()


def handed_to_a_program() -> Dict[str, Any]:
    """Returns the arguments of `subprocess.run` with which a program holds this process's locks
    too, should it outlive the process."""
    handles = [lock._handle for lock in _held.locks if lock._handle is not None]
    if sys.platform == "win32":
        for handle in handles:
            os.set_handle_inheritable(handle, True)
        return {"startupinfo": subprocess.STARTUPINFO(lpAttributeList={"handle_list": handles})} if handles else {}
    return {"pass_fds": handles}
