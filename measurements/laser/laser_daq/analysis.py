"""Bounded offline analysis jobs; every subprocess reads a closed ROOT file."""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import subprocess
import sys
import time

from .output import write_json


SCRIPT = Path(__file__).resolve().parents[1] / "laser_self_trigger/l1diff0_check_final_with_deltatot_update.py"


def analyze(directory, row, col):
    directory = Path(directory).resolve()
    command = [sys.executable, "-u", str(SCRIPT), str(directory / "events.root"),
        "--require-selected-pixel", "--row", str(row), "--col", str(col),
        "--pulse-gap-ns", "125", "--fit-bins", "19", "--cal-lo", "160", "--cal-hi", "200",
        "--tot-lo", "0", "--tot-hi", "300", "--toa-lo", "0", "--toa-hi", "1000",
        "--max-delta-tot", "5"]
    start = time.monotonic()
    record = {"command": command, "complete": False}
    try:
        with (directory / "analysis.log").open("w") as log:
            result = subprocess.run(command, cwd=SCRIPT.parent, stdout=log,
                                    stderr=subprocess.STDOUT, timeout=300, check=True)
        record.update(complete=True, returncode=result.returncode)
    except BaseException as exc:
        record["error"] = repr(exc)
        raise
    finally:
        record["wall_seconds"] = time.monotonic() - start
        write_json(directory / "analysis_job.json", record)
    return record


class AnalysisPool:
    def __init__(self, enabled=True, max_pending=8, worker=analyze):
        if max_pending < 1:
            raise ValueError("max_pending must be positive")
        self.enabled, self.max_pending, self.worker = enabled, max_pending, worker
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="laser-analysis") if enabled else None
        self.pending = []

    def check(self):
        for future in list(self.pending):
            if future.done():
                future.result()  # failure is re-raised to the acquisition owner
                self.pending.remove(future)

    def wait_for_capacity(self):
        self.check()
        while len(self.pending) >= self.max_pending:
            self.pending[0].result()
            self.pending.pop(0)

    def submit(self, directory, row, col):
        if self.pool is not None:
            self.wait_for_capacity()
            self.pending.append(self.pool.submit(self.worker, directory, row, col))

    def close(self):
        if self.pool is not None:
            self.pool.shutdown(wait=True, cancel_futures=False)
            self.check()
