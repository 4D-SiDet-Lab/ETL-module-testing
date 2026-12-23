#!/usr/bin/env python3
"""Profile one normal DAQ run without changing collection settings.

Usage: python profile_laser_run.py --profile-dir PATH -- [normal v12 arguments]
Writes cProfile, inclusive phase timings, timestamped log, and invocation metadata.
The hardware/motion authorization requirements are the same as for v12 itself.
"""

import argparse
import cProfile
import functools
import importlib
import json
import pstats
import sys
import time
from pathlib import Path


class TimestampLog:
    def __init__(self, terminal, handle, start):
        self.terminal, self.handle, self.start = terminal, handle, start
        self.line_start = True

    def write(self, text):
        self.terminal.write(text)
        for piece in text.splitlines(keepends=True):
            if self.line_start:
                self.handle.write(f"[{time.perf_counter() - self.start:10.4f}s] ")
            self.handle.write(piece)
            self.line_start = piece.endswith("\n")
        self.handle.flush()
        return len(text)

    def flush(self):
        self.terminal.flush()
        self.handle.flush()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile-dir", required=True)
    parser.add_argument("--timing-only", action="store_true", help="Measure phases without cProfile overhead")
    parser.add_argument("daq_args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    daq_args = args.daq_args
    if daq_args[:1] == ["--"]:
        daq_args = daq_args[1:]
    if not daq_args:
        parser.error("Supply v12 arguments after --")
    dest = Path(args.profile_dir).resolve()
    dest.mkdir(parents=True, exist_ok=False)
    (dest / "invocation.json").write_text(json.dumps({
        "python": sys.executable, "argv": daq_args, "cwd": str(Path.cwd()),
        "timing_only": args.timing_only,
        "note": "Phase times are inclusive and overlap; cProfile adds overhead. Child processes are timed as whole subprocess calls.",
    }, indent=2))
    phases = {}

    def timed(label, function):
        @functools.wraps(function)
        def wrapper(*a, **kw):
            start = time.perf_counter()
            try:
                return function(*a, **kw)
            finally:
                phases.setdefault(label, []).append(time.perf_counter() - start)
        return wrapper

    profiler = cProfile.Profile()
    start = time.perf_counter()
    old_stdout, old_stderr, old_argv = sys.stdout, sys.stderr, sys.argv
    outcome = "failed"
    with (dest / "run.log").open("w") as log:
        sys.stdout = TimestampLog(old_stdout, log, start)
        sys.stderr = TimestampLog(old_stderr, log, start)
        if not args.timing_only:
            profiler.enable()
        try:
            daq = importlib.import_module("dy_laser_self_trigger_standalone_v12")
            for name in (
                "connect_hardware", "configure_laser_pixel", "set_l1a_delay", "self_trigger_setup",
                "enable_staged_all_pixel_trigger", "acquire", "acquire_scan_hitmap",
                "open_event_outputs", "close_event_outputs", "drain_fifo_once", "read_fifo_chunk",
                "read_fifo_words", "decode_fifo_words", "build_event_records", "save_chunk_payload",
                "write_event_outputs", "records_to_root_arrays", "event_target_value", "monitor_line",
            ):
                setattr(daq, name, timed(name, getattr(daq, name)))
            original_run = daq.subprocess.run

            def subprocess_run(command, *a, **kw):
                label = "subprocess:" + Path(command[1]).name
                return timed(label, original_run)(command, *a, **kw)

            daq.subprocess.run = subprocess_run
            sys.argv = [daq.__file__, *daq_args]
            daq.main()
            outcome = "completed"
        finally:
            profiler.disable()
            elapsed = time.perf_counter() - start
            sys.stdout, sys.stderr, sys.argv = old_stdout, old_stderr, old_argv
            if "original_run" in locals():
                daq.subprocess.run = original_run
            if not args.timing_only:
                profiler.dump_stats(str(dest / "run.prof"))
            (dest / "timings.json").write_text(json.dumps({
                "outcome": outcome, "wall_seconds": elapsed,
                "phases": {name: {"calls": len(values), "total_seconds": sum(values),
                                  "min_seconds": min(values), "max_seconds": max(values),
                                  "samples_seconds": values} for name, values in phases.items()},
            }, indent=2))
            if not args.timing_only:
                with (dest / "pstats.txt").open("w") as report:
                    stats = pstats.Stats(profiler, stream=report)
                    stats.sort_stats("cumulative").print_stats(100)
                    stats.sort_stats("tottime").print_stats(80)
            print(f"Profile {outcome}: {elapsed:.3f}s; artifacts: {dest}")


if __name__ == "__main__":
    main()
