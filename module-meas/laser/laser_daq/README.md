# Reusable laser acquisition and scans

New entry points:

- `python -m laser_daq {acquire,position,tune,qc}`: shared entry point; adaptive
  r3c15 through r0c15 QC is described in [the QC guide](../docs/laser_qc.md).
  `mip` finds each pixel's TUNE for mean TOT 100 and its resolution, for columns
  15/14/13 along the measured Y–Z tilt ([MIP resolution guide](../docs/laser_mip.md)).

- `laser_acquire.py`: one selected-pixel point.
- `position_y_scan_v2.py`: position sequence at an explicit TUNE value.
- `tune_scan_v2.py`: TUNE sequence at one position, using the saved TOT1 pixel position by default.

`dy_laser_self_trigger_standalone_v12.py`, the original scan scripts, and the existing motion/PILAS helpers were left unchanged during this refactor. The new package imports v12's setup, decoding, event-building, and schema helpers without calling its `main()` or monkey-patching it. Keep that reference file available when running these entry points.

This implementation supports the **selected-pixel scans** used in the profiling run. It does not replace v12's all-pixel, burst, or hitmap acquisition modes.

## Run examples

From the repository root, using the same environment as v12:

```bash
source setup.sh

# Validate one point without opening devices or creating output files.
.venv/bin/python laser_acquire.py \
  --baseline-yaml results/667/2026-09-14-15-25-57/module_667_etroc_1_baseline_auto.yaml \
  --row 4 --col 15 --position 49.54214525980231 --tune 90 \
  --max-events 20000 --timeout 180 \
  --output-dir laser_self_trigger/refactored_point_r4c15_tune90 \
  --dry-run

# Validate a position scan: start included, stop excluded.
.venv/bin/python position_y_scan_v2.py \
  --baseline-yaml results/667/2026-09-14-15-25-57/module_667_etroc_1_baseline_auto.yaml \
  --row 4 --col 15 --start 49.3 --stop 49.8 --step 0.1 --tune 90 \
  --output-dir laser_self_trigger/refactored_position_scan \
  --dry-run

# Tune scans accept --z MM to hold (and lock-check) the lab jack height.
# Validate a tune scan at a newly measured position.
.venv/bin/python tune_scan_v2.py \
  --baseline-yaml results/667/2026-09-14-15-25-57/module_667_etroc_1_baseline_auto.yaml \
  --row 4 --col 15 --position 49.5 --values 90 89 88 \
  --output-dir laser_self_trigger/refactored_tune_scan \
  --dry-run
```

Remove `--dry-run` to execute a plan. Every output directory must be new. The baseline file is required explicitly because the original position and tune scripts use different baselines. Module 667 / slot 1 / ETROC 1 / RB 0 / KCU 192.168.0.10 are defaults and can be overridden; use `--help` for all settings.

Tune scans also accept `--start 96 --midpoint 80 --end 0`: unit steps above the midpoint, steps of 5 below it, then the specified end. An end other than zero is respected. `--position` uses a newly measured position, and `--pixel-positions` selects another position JSON. The existing `outputs/667/pixel_positions.json` predates the recorded homing time and is rejected until replaced with dated measurements. Position ranges support a negative step for descending scans.

## Stopping and sample size

- Default **event mode**: reach at least 20,000 hardware `EVENT_CNT` events, or fail after the explicit timeout (default 180 s). No duration-derived loop-count cap remains. `--max-events` changes the target.
- **Duration mode**: `--duration 60` records for 60 elapsed seconds, regardless of loop speed. It is mutually exclusive with `--max-events`. This is useful when intentionally measuring weak/no-signal points that cannot reach an event target. Set `--timeout` at least as large as the duration.
- All final-drain events are kept. Counter polling every 50 ms can overshoot a target; the target is a minimum, not an exact event count or a cut on the output file. The hardware counter is not the selected-pair count used by analysis.
- Timeouts, writer failures, hardware errors, nonempty final FIFO, and newly lost FIFO words make a run incomplete and stop the scan. A reached hardware target with no selected-pixel hits also fails. A duration run may legitimately have zero events and produces a valid empty ROOT tree.
- Flagged decoded chunks are retained and marked `quality_flagged`; their presence does not automatically stop a completed scan. **Complete describes completion of the acquisition contract, not demonstrated precision or error-free decoding.**

At the observed rate of ~240 hardware events/s, a real 20,000-event run still requires about 83 seconds of collection. The speed improvements remove avoidable work; they do not establish that fewer events give equivalent precision.

## Components

| File | Responsibility |
|---|---|
| `config.py` | Validated settings and points; adapts to v12's helper arguments |
| `session.py` | One board/module setup per scan, one owner of hardware commands, persistent stage and PILAS connections |
| `acquisition.py` | Explicit stopping policy, idle backoff, throttled counter polling, final drain, quality and timing summaries |
| `root_writer.py` | v12's `Events` schema with explicitly typed flat buffers and jagged offsets |
| `output.py` | Bounded output queue, batched ROOT writes, streamed chunk diagnostics, atomic final ROOT publication |
| `analysis.py` | One background analysis subprocess at a time, at most two outstanding jobs, checked exit codes and a 300 s process timeout |
| `scan.py` | Full-plan validation, point metadata, hardware reuse, analysis overlap, and scan completion |
| `cli.py` | Shared CLI and dry-run planning |

The main thread owns every KCU/FIFO/stage/PILAS call. The output thread owns the ROOT file and consumes decoded payloads through a bounded queue. Offline analysis uses a separate subprocess and only receives a closed `events.root`. No worker operates the hardware. Completed analysis failures are checked during acquisition; triggers are stopped before waiting for output or analysis cleanup.

Hardware configuration and trigger setup run once per scan. Every point still stops and verifies the trigger gate, checks stage status/position, applies and reads back TUNE, resets the FIFO/event counter, and verifies trigger readiness. The baseline/configuration and selected pixel are fixed for a session; start a new session to change those settings.

## Motion and controller behavior

Every point and every motion boundary validates a finite **0 <= position < 60 mm**. The entire point sequence is validated before opening devices, including an unsafe point later in a scan. Position scan endpoints must also lie inside that envelope, even though `--stop` is excluded.

The stage must already be homed and stationary, with a position inside the envelope. This code issues no homing commands. It skips a move only if the readback is within one controller position count (1/409600 mm) of the target, waits for commanded moves to finish, and verifies the final readback within 0.001 mm. The actual readback is recorded. Stage channel 1 and `/dev/ttyUSB0` are defaults. TUNE is validated in 0..100 with 0.1 resolution, using the existing PILAS protocol/readback checks on `/dev/ttyUSB1`.

These software checks validate commands and readbacks; they are not a physical travel interlock. Normal shutdown stops DAQ triggers and closes connections, leaving the stage and TUNE at the last requested point. It does not move to a park/home position or change the laser's emission setting. Software never switches emission on or off (see [docs/pilas_tune.md](../docs/pilas_tune.md#laser-emission-is-manual-only)); every session, point, and trigger start instead requires the operator to have turned emission on at the controller.

## Output and tuning

Each new scan directory contains `scan.json` and one subdirectory per point:

```text
scan.json
point_0000_tune90_r4c15_49.542145260mm_selected/
    point.json
    summary.json
    events.root
    chunks.jsonl
    chunk_*_BAD.pkl               # only when flagged
    raw32.dat                    # with --save-raw-dat
    analysis.log
    analysis_job.json
    double_pulse_plots_l1diff0_FIX_current_setup/
```

- The ROOT tree preserves the existing field names, types, numeric values, and record order. The batching queue does not alter event grouping or decoder interpretation. Typed jagged construction additionally supports full-width unsigned raw values that v12's array conversion rejects.
- `--batch-records 1000` sets the maximum records per extension; `--flush-interval 1` flushes a smaller pending batch after a second, and closing flushes the tail. `events.partial.root` is renamed to `events.root` only after the writer closes successfully. Partial failed files are not submitted to analysis. A successfully flushed file from an incomplete acquisition remains available with its failure summary.
- `--writer-queue-size 8` bounds queued chunks. A full queue applies backpressure; `--writer-queue-timeout 10` stops acquisition if the writer cannot keep up. Accepted payloads are not silently discarded. An indefinitely stuck writer is reported as incomplete; the thread cannot be forcibly cancelled, and its file must not be treated as complete.
- FIFO idle polling starts at `--read-interval 0.002`, backing off to `--idle-max-interval 0.02` while empty. `--counter-interval 0.05` controls hardware event-count queries separately. Set idle maximum equal to the read interval to disable backoff, or reduce the counter interval when less target overshoot matters.
- `summary.json` is compact and contains totals, one full run hitmap, timings, statuses, lost-word delta, and quality flags. **Its versioned schema differs from v12.** Nonempty per-chunk summaries stream to `chunks.jsonl`, with `pixel_hits` replacing the full 16×16 map. Empty chunks are counted in the run summary. Existing code that consumes v12's `result.chunks` must adapt; the event ROOT schema and offline analysis summary format remain compatible.
- Writer timing runs concurrently with acquisition timing, so those values overlap and must not be summed to compute wall time. `wall_seconds` and `trigger_seconds` record the corresponding elapsed intervals directly.
- `--no-analysis` disables automatic analysis. Otherwise the original analysis script/cuts are used: 125 ns gap, CAL (160,200), TOT (0,300), TOA (0,1000), absolute delta-TOT <=5, 19 display bins, selected row/column. Scan completion waits for all analysis jobs. `analysis_job.json` records the exact command and result.

The first version deliberately keeps v12's FIFO transaction sizes and chunk-local event construction. The underlying FIFO reader can block while draining and can retry internally; acquisition deadlines are checked between those calls, not enforced inside the driver. Changing block sizes or implementing a streaming event assembler requires separate boundary/decoding validation. A thread also shares Python execution time with the acquisition owner; live benchmarking is still needed to measure contention and any remaining FIFO pressure.

## Validation and measured writer improvement

Run the offline tests:

```bash
.venv/bin/python -m unittest discover -s tests -p test_laser_daq.py -v
.venv/bin/python -m unittest discover -s tests -p test_motion_safety.py -v
```

The 23 refactor tests cover reference-compatible ROOT values/types/order, multi-hit and empty vectors, unsigned raw values, empty runs, tail flushing, bounded queues and closing a full queue, writer/analysis failures, acquisition cleanup, event/duration stopping, lost-word failures, scan session reuse, and motion validation. They open no hardware.

Offline replay of **all 19,998 event records** in the saved row 4 / col 15 / TUNE 90 profiling file produced:

| Writer | Extensions | Write time | File bytes |
|---|---:|---:|---:|
| v12, original recorded chunk grouping | 4,736 | 24.876 s | 19,789,924 |
| New typed writer, batches of 1,000 | 20 | 0.220 s | 585,818 |

Every field, type, and event ordering was checked against the source for both rewrites. The ~113× ratio is **writer-only**, with data already in memory; it is not a whole-run speedup, a threaded-pipeline benchmark, or a physical precision comparison. Live one-second flushes will generally produce smaller batches than this offline benchmark. No hardware runs were made with the refactored implementation during this change.

Results: `laser_self_trigger/refactor_validation_r4c15_tune90_20260915/benchmark.json`. Reproduce using a new output directory:

```bash
.venv/bin/python benchmark_laser_output.py \
  laser_self_trigger/profiling_r4c15_tune90_20260915/acquisition/events.root \
  --output-dir /tmp/laser_writer_benchmark_new
```

The benchmark uses an explicit local memory-mapped ROOT source to avoid the sandbox's fsspec asynchronous-thread stall observed during the original profiling work. Production analysis uses the original script; on this setup it should run in the normal host environment.
