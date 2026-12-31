import errno
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from threading import Thread, Timer

import pytest

from aqt.exceptions import DiskAccessNotPermitted
from aqt.helper import Settings, setup_logging
from aqt.lock import holds, only_run_in

HOLD = """
import sys
from pathlib import Path
from aqt.lock import only_run_in

with only_run_in(Path(sys.argv[1])):
    print("held", flush=True)
    sys.stdin.read()
"""


OUTLIVE = """
import subprocess, sys
from pathlib import Path
from aqt.lock import handed_to_a_program, only_run_in

with only_run_in(Path(sys.argv[1])):
    program = subprocess.Popen(
        [sys.executable, "-c", "import time; print('runs', flush=True); time.sleep(2)"], **handed_to_a_program()
    )
    program.wait()
"""


def log_to_stderr():
    """Not a fixture, since pytest gives a test another stderr than its fixtures"""
    Settings.load_settings()
    setup_logging()


@contextmanager
def another_run_that_holds(file: Path):
    environment = {**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent)}
    command = [sys.executable, "-c", HOLD, str(file)]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=environment) as other:
        try:
            assert other.stdout.readline().strip() == b"held"
            yield other
        finally:
            other.kill()


def test_a_second_run_waits_for_the_first_and_says_so(tmp_path, capsys):
    log_to_stderr()
    file = tmp_path / "lock"
    with another_run_that_holds(file) as other:
        start = time.monotonic()
        Timer(0.5, other.stdin.close).start()
        with only_run_in(file):
            assert time.monotonic() - start > 0.4
    waiting = f"INFO    : Waiting for another aqt to finish, which holds {os.path.realpath(file)}"
    assert capsys.readouterr().err.splitlines() == [waiting]


def test_the_lock_of_a_killed_run_is_free(tmp_path):
    file = tmp_path / "lock"
    with another_run_that_holds(file) as other:
        other.kill()
        start = time.monotonic()
        with only_run_in(file):
            assert time.monotonic() - start < 5


def test_a_lock_is_taken_once_in_a_process_and_its_file_stays(tmp_path):
    file = tmp_path / "folder" / "lock"
    assert not holds(file)
    with only_run_in(file):
        with only_run_in(file):
            assert holds(file)
        assert holds(file)
    assert not holds(file)
    assert file.is_file()
    with only_run_in(file):
        assert holds(file)


@pytest.mark.skipif(sys.platform == "win32", reason="Every file system of Windows knows its locks")
def test_a_file_system_without_locks_is_used_all_the_same(monkeypatch, tmp_path, capsys):
    log_to_stderr()

    def no_locks(*args):
        raise OSError(errno.ENOTSUP, "Operation not supported")

    monkeypatch.setattr("aqt.lock.fcntl.flock", no_locks)
    file = tmp_path / "lock"
    with only_run_in(file):
        with only_run_in(file):
            assert not holds(file)
    assert capsys.readouterr().err.count("WARNING : No lock could be taken") == 1


@pytest.mark.skipif(sys.platform == "win32", reason="Windows does not refuse files in a read-only folder")
def test_a_folder_that_cannot_be_written_to_is_named(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("Nothing is refused to root")
    folder = tmp_path / "folder"
    folder.mkdir(mode=0o555)
    with pytest.raises(DiskAccessNotPermitted) as error:
        with only_run_in(folder / "lock"):
            pass
    assert f"Failed to write to {os.path.realpath(folder)}: Permission denied" in str(error.value)


def test_a_program_that_outlives_a_killed_run_holds_its_lock(tmp_path):
    file = tmp_path / "lock"
    environment = {**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent)}
    with subprocess.Popen([sys.executable, "-c", OUTLIVE, str(file)], stdout=subprocess.PIPE, env=environment) as run:
        assert run.stdout.readline().strip() == b"runs"
        start = time.monotonic()
        run.kill()
        with only_run_in(file):
            assert time.monotonic() - start > 1


@pytest.mark.parametrize("error", (errno.ENOSPC, errno.EDQUOT))
@pytest.mark.skipif(sys.platform == "win32", reason="Windows locks a file by opening it")
def test_a_disk_too_full_for_a_lock_does_not_stop_a_run(monkeypatch, tmp_path, capsys, error):
    log_to_stderr()

    def full(*args):
        raise OSError(error, "No space left on device")

    monkeypatch.setattr("aqt.lock.os.open", full)
    with only_run_in(tmp_path / "lock"):
        assert not holds(tmp_path / "lock")
    warning = f"WARNING : No lock could be taken in {tmp_path} (No space left on device)"
    assert capsys.readouterr().err.startswith(warning)


def test_another_thread_of_the_process_waits_too(tmp_path):
    file = tmp_path / "lock"
    order = []

    def second():
        with only_run_in(file):
            order.append("second")

    with only_run_in(file):
        thread = Thread(target=second)
        thread.start()
        time.sleep(0.3)
        order.append("first")
    thread.join(10)
    assert order == ["first", "second"]
