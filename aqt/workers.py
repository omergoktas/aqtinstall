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
import multiprocessing
import os
import pickle
import signal
import traceback
from collections import deque
from contextlib import suppress
from multiprocessing.connection import Connection, wait
from multiprocessing.managers import SyncManager
from multiprocessing.process import BaseProcess
from threading import Thread
from types import TracebackType
from typing import Any, Callable, Dict, List, Optional, Self, Sequence, Tuple, Type, cast

from aqt.exceptions import DOCS_CONFIG, WorkerDied
from aqt.lock import FolderLock, hold_with_the_main_process, locks_held


class RemoteTraceback(Exception):
    """The traceback of an error in a worker, as text, since a traceback itself cannot leave its process."""

    def __str__(self) -> str:
        return f"\n{self.args[0]}"


def _end_with(main_process: Connection) -> None:
    """Ends this process as soon as the main process is gone, however that ended."""

    def watch() -> None:
        try:
            main_process.recv()
        except (EOFError, OSError):
            pass
        os._exit(1)

    Thread(target=watch, daemon=True).start()


def _work(work: Callable[..., None], tasks: Connection, main_process: Connection, locks: List[FolderLock]) -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl+C reaches every process; the main one decides
    hold_with_the_main_process(locks)
    _end_with(main_process)
    with suppress(EOFError, ConnectionError):  # Nothing is left to do, or the main process is gone
        while True:
            arguments = tasks.recv()
            error: Optional[Exception] = None
            text = ""
            try:
                work(*arguments)
            except Exception as e:
                error, text = e, traceback.format_exc()
                try:
                    pickle.loads(pickle.dumps(e))
                except Exception:
                    error = RuntimeError(f"{type(e).__name__}: {e}")
            tasks.send((error, text))


def _died(process: BaseProcess) -> WorkerDied:
    process.join(5)
    return WorkerDied(
        f"A process of the installer ended unexpectedly, with exit code {process.exitcode}.",
        suggested_action=[
            "The system may have run out of memory. Please free up some, or reduce your 'concurrency' "
            f"setting (see {DOCS_CONFIG})."
        ],
    )


class Workers:
    """
    The processes of one install: the workers, and the manager that holds what they share.

    They end with the main process, even when it is killed, and the workers hold its folder locks
    until then.
    """

    def __enter__(self) -> Self:
        self._context = multiprocessing.get_context("spawn")
        self._watched, self._here = self._context.Pipe(duplex=False)
        self.manager = SyncManager(ctx=self._context)
        try:
            self.manager.start(_end_with, (self._watched,))
        except BaseException:
            self._here.close()
            raise
        return self

    def __exit__(
        self, kind: Optional[Type[BaseException]], error: Optional[BaseException], trace: Optional[TracebackType]
    ) -> None:
        try:
            self.manager.shutdown()
        finally:
            self._watched.close()
            self._here.close()

    def run(self, work: Callable[..., None], tasks: Sequence[Tuple[Any, ...]], count: int) -> None:
        """
        Calls `work` with the arguments of each task, in up to `count` processes at once, and
        returns when all are done. An error of one call ends all processes and is raised here, and
        so does Ctrl+C, or a process that dies, such as one the system kills when memory runs out.
        """
        waiting = deque(tasks)
        workers: Dict[Connection, BaseProcess] = {}
        manager: BaseProcess = self.manager._process  # type: ignore[attr-defined]
        try:
            for _ in range(min(max(count, 1), len(tasks))):
                here, there = self._context.Pipe()
                worker = self._context.Process(target=_work, args=(work, there, self._watched, locks_held()), daemon=True)
                worker.start()
                there.close()
                workers[here] = worker
                here.send(waiting.popleft())
            busy = dict(workers)
            while busy:
                ready = wait([*busy, manager.sentinel])
                if manager.sentinel in ready:
                    raise _died(manager)
                for connection in cast(List[Connection], ready):
                    try:
                        error, text = connection.recv()
                        is_done = error is not None or not waiting
                        if not is_done:
                            connection.send(waiting.popleft())
                    except (EOFError, OSError) as e:
                        raise _died(busy[connection]) from e
                    if error is not None:
                        if wait([manager.sentinel], 0.5):  # The worker's error came of that
                            raise _died(manager)
                        raise error from RemoteTraceback(text)
                    if is_done:
                        connection.close()  # which ends the worker
                        del busy[connection]
        except BaseException:
            for process in workers.values():
                process.kill()
            raise
        finally:
            for here in workers:
                here.close()
            for process in workers.values():
                process.join()
