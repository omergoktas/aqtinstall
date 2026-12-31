import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from threading import Timer

import pytest

from aqt.exceptions import WorkerDied
from aqt.lock import only_run_in
from aqt.workers import Workers

SLEEP = "import time; time.sleep(20)"

RUN = """
import sys
from pathlib import Path
from aqt.lock import only_run_in
from aqt.workers import Workers

if __name__ == "__main__":
    folder = Path(sys.argv[1])
    work = "import time; open({!r}, 'w').close(); time.sleep(20)"
    with only_run_in(folder / "lock"), Workers() as workers:
        workers.run(exec, [(work.format(str(folder / name)),) for name in ("first", "second")], 2)
"""


@pytest.fixture(autouse=True)
def ends_soon():
    """No test here waits for a worker that sleeps"""
    start = time.monotonic()
    yield
    assert time.monotonic() - start < 10


def test_workers_do_every_task(tmp_path):
    files = [tmp_path / str(number) for number in range(5)]
    with Workers() as workers:
        workers.run(exec, [(f"open({str(file)!r}, 'w').close()",) for file in files], 2)
    assert all(file.exists() for file in files)


def test_an_error_ends_all_workers_and_is_raised_with_its_traceback():
    with pytest.raises(FileNotFoundError) as error, Workers() as workers:
        workers.run(exec, [("open('/nowhere/at/all')",), (SLEEP,)], 2)
    assert error.value.filename == "/nowhere/at/all"
    assert "Traceback" in str(error.value.__cause__)


def test_an_error_that_cannot_leave_its_process_is_told():
    odd = "class Odd(Exception):\n    pass\nraise Odd('of its own kind')"
    with pytest.raises(RuntimeError) as error, Workers() as workers:
        workers.run(exec, [(odd,)], 1)
    assert str(error.value) == "Odd: of its own kind"


def test_a_worker_that_dies_ends_all_workers():
    with pytest.raises(WorkerDied) as error, Workers() as workers:
        workers.run(exec, [("import os; os._exit(3)",), (SLEEP,)], 2)
    assert "with exit code 3" in str(error.value)


@pytest.mark.parametrize("last, error", [("import os; os._exit(3)", WorkerDied), ("raise ValueError", ValueError)])
def test_what_becomes_of_the_last_task_that_had_to_wait_is_told(last, error):
    with pytest.raises(error), Workers() as workers:
        workers.run(exec, [("pass",), ("pass",), ("pass",), (last,)], 2)


def test_a_manager_that_dies_ends_all_workers():
    with pytest.raises(WorkerDied), Workers() as workers:
        Timer(1, workers.manager._process.kill).start()
        workers.run(exec, [(SLEEP,), (SLEEP,)], 2)


def test_ctrl_c_ends_all_workers():
    def press() -> None:
        if sys.platform == "win32":
            signal.raise_signal(signal.SIGINT)
        else:
            os.kill(os.getpid(), signal.SIGINT)

    # A shell starts a command in the background with Ctrl+C ignored
    before = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        with pytest.raises(KeyboardInterrupt), Workers() as workers:
            Timer(1, press).start()
            workers.run(exec, [(SLEEP,), (SLEEP,)], 2)
    finally:
        signal.signal(signal.SIGINT, before)


def test_an_interrupt_while_the_workers_are_stopped_leaves_none_waiting(monkeypatch):
    def interrupted(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr("multiprocessing.process.BaseProcess.kill", interrupted)
    with pytest.raises(KeyboardInterrupt), Workers() as workers:
        workers.run(exec, [("raise ValueError",), ("import time; time.sleep(1)",)], 2)


def test_workers_end_with_a_main_process_that_is_killed_and_hold_its_lock_until_then(tmp_path):
    environment = {**os.environ, "PYTHONPATH": str(Path(__file__).parent.parent)}
    with subprocess.Popen([sys.executable, "-c", RUN, str(tmp_path)], env=environment) as main:
        while not (tmp_path / "first").exists() or not (tmp_path / "second").exists():
            assert main.poll() is None
            time.sleep(0.05)
        main.kill()
    with only_run_in(tmp_path / "lock"):
        pass
