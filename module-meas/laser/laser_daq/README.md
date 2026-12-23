# laser_daq: laser scans of an ETL module

`python -m laser_daq <command>` moves the laser across the module (Y stage and
lab jack Z), sets the PILAS intensity (TUNE), and records self-triggered ETROC
data, one selected pixel at a time. The steps below take a freshly mounted
module, with baselines taken and readout working, through to per-pixel
resolution and position maps. Each step links to its write-up in `docs/`,
which also has past results.

> Laser safety: software never switches the laser on or off. A person turns
> emission on at the PILAS controller (key switch, then the front-panel ON
> button). Every scan checks that emission is on and stops if it is off. If that
> happens, ask the operator to turn it on; do not work around it. See
> [docs/pilas_tune.md](../docs/pilas_tune.md#laser-emission-is-manual-only).
>
> X never moves. No scan commands the X stage (channel 2), which sits close to
> the hybrid module. Scans move only Y (channel 1) and the lab jack (Z). To read
> columns 14 and 13, a scan switches which pixel is enabled.

## The workflow

| Step | What | Command | Result you use next |
|---|---|---|---|
| 1 | Home the stage and lab jack, if not homed | `dy_motion_v1.py --home`, `labjack_controller.py --home` | all axes homed |
| 2 | Find where the beam hits the pixels | `laser_daq locate` | lit pixel, rough Y/Z center |
| 3 | Scan one pixel to find its midpoint | `laser_daq rows --rows 0` (plus `z` for Z) | r0c15 midpoint Y (and Z) |
| 4 | Step 1.3 mm across rows, switch columns 15/14/13, get the resolution heatmap | `laser_daq mip` | `resolution_map.png`, `mip_resolution.csv` |
| 5 | Y-Z scan: per-pixel Y and Z positions and the tilt | `laser_daq rows`, then `laser_daq yz` | `rows.json`, `yz_diagnostics.json` |

> Step 4 needs each row's Y position. The fastest is `mip --r0-y <step-3
> midpoint> --z <Z>`: fixed 1.3 mm steps from r0c15, nothing measured. Better
> centered is the step-5a `rows` scan of all 16 rows (`mip --rows-json
> …/rows.json`): every row uses its fitted Y center and that scan's single Z.
> The full Y-Z scan (5b, `--tilt-json`) is needed only to follow a Z tilt
> across the module.

Run everything from the repository root after `source setup.sh`.

### Options every command needs

- `--baseline-yaml results/<moduleid>/<timestamp>/module_<moduleid>_etroc_<n>_baseline_auto.yaml`:
  the baseline you just took. Thresholds are set to baseline + `--dac-offset`
  (default 20).
- `--moduleid <moduleid>`: the default is 667, so always set it for a new
  module. Also set `--module <slot>`, `--etroc-pos <n>`, `--rb <n>` and
  `--kcu <ip>` if they differ from the defaults (slot 1, ETROC 1, RB 0,
  192.168.0.10).
- `--decode-mode merge-low-high`: every recent run used it.
- `--output-dir laser_self_trigger/<name>`: must be a new directory, except
  when resuming (see below). A name like `<moduleid>_rows_c15_<date>` makes runs
  easy to find later.
- `--dry-run`: run every command with this first. It validates the settings and
  prints the plan (positions, point count) without touching hardware. Remove it
  to take data.
- `--y-min/--y-max` (locate, rows, mip): a Y interval you have physically
  checked is clear of cables. Module 667 used 0 to 59.8 mm; a new mounting may
  not allow the same range.

The examples below show only the options specific to each step. Add the ones
above to every command.

### Step 1: Check and home the axes

```bash
.venv/bin/python pilas_controller.py --inspect      # TUNE, mode; emission must be on to take data
.venv/bin/python dy_motion_v1.py --inspect          # X and Y: homed, enabled, position
.venv/bin/python labjack_controller.py --inspect    # Z: homed, fault-free, position
```

- Each stage channel's front-panel button on the APT controller must be lit
  green. A disabled channel still reports moves as done without moving.
- Home an axis only when `--inspect` says it is not homed, or after a power loss
  or re-enabling a channel. Scans never home anything themselves:
  ```bash
  .venv/bin/python dy_motion_v1.py --home --axis y
  .venv/bin/python dy_motion_v1.py --home --axis x
  .venv/bin/python labjack_controller.py --home
  ```
  Homing also restores the 5 mm/s stage velocity the scans require. Details are
  in [docs/laser_homing.md](../docs/laser_homing.md) and [docs/labjack.md](../docs/labjack.md).
- X must already sit where the beam crosses column 15 (X = 0.000 mm for module
  667). The scans read X and record it at the start and end.
- A person turns laser emission on.

### Step 2: Locate the pixels (`locate`)

`locate` steps through a Y-Z grid at 0.65 mm (half the 1.3 mm pixel pitch) and
counts triggers on the column-15 rows. When it finds a lit pixel it stops,
centers on it with a Y sweep and then a Z sweep, and leaves the stage there.

```bash
.venv/bin/python -m laser_daq locate <common options> \
  --y-min 0 --y-max 59.8 --z-start 0 --z-stop 12 --prefilter --tune 90 \
  --output-dir laser_self_trigger/<moduleid>_locate_<date>
```

- The result is the `"center"` entry of `locate.json`: `pixel` (e.g. `r0c15`),
  `center_y_mm` and `center_z_mm`. Both sweeps in `locate_center.png` should be
  `bracketed`.
- This center is the middle of the region where the pixel fires at all, which
  is the pixel widened by the beam size. Use it as the starting point for step 3.
- If nothing is lit, widen Z: rerun with `--resume` and a larger `--z-stop`
  in the same output directory. If you already know roughly where the beam is,
  skip the grid with `--center-at Y Z`.
- Module 667 found r0c15 at Y = 38.330, Z = 9.925 mm.
- Details: [docs/laser_locate.md](../docs/laser_locate.md).

### Step 3: Find one pixel's midpoint (`rows --rows 0`)

This scans the pixel ±1 mm in Y (21 points, 0.1 mm steps) at the located Z and
fits a parabola to mean TOT within 0.5 mm of the maximum. The fit must have
R² ≥ 0.9 and its peak inside the window.

```bash
.venv/bin/python -m laser_daq rows <common options> \
  --rows 0 --first-center <center_y_mm> --z <center_z_mm> --tune 90 \
  --y-min 0 --y-max 59.8 \
  --output-dir laser_self_trigger/<moduleid>_midpoint_r0c15_<date>
```

- If locate found a different row `rN`, use `--rows N`.
- The midpoint is `pixels[0].fit.center_y_mm` in `rows.json`, plotted in
  `rows_mean_tot_grid.png`.
- For the Z midpoint, step 2's half-max Z center is usually enough. For a
  mean-TOT Z profile, run a Z scan at the fitted Y:
  ```bash
  .venv/bin/python -m laser_daq z <common options> --row 0 --col 15 \
    --position <center_y_mm> --start <Z-1> --stop <Z+1> --step 0.1 --tune 90 \
    --output-dir laser_self_trigger/<moduleid>_z_r0c15_<date>
  ```
  This prints mean TOT per point for any `acquire`, `position`, `z` or `tune`
  run on column 15 (change `<run>` and the row number `0`):
  ```bash
  .venv/bin/python -c '
  import glob, json
  from laser_daq.qc import point_stats
  for d in sorted(glob.glob("laser_self_trigger/<run>/point_*")):
      p = json.load(open(d + "/point.json"))
      print(p["position_mm"], p["z_mm"], p["tune"], point_stats(d, 0))'
  ```

### Step 4: Resolution heatmap (`mip`)

For each row, `mip` moves to that row's spot on column 15 and measures columns
15, 14 and 13 in turn, enabling one pixel at a time. For each pixel it searches
for the TUNE that gives mean TOT 100 ± 2.5 (the MIP-equivalent level), takes a
20,000-event acquisition, and runs the timing analysis.

```bash
.venv/bin/python -m laser_daq mip <common options> \
  --rows-json laser_self_trigger/<moduleid>_rows_c15_<date>/rows.json \
  --tune-guess 96.4 --y-min 0 --y-max 59.8 \
  --output-dir laser_self_trigger/<moduleid>_mip_c15_c14_c13_<date>
```

- Give the spots with exactly one of:
  - `--rows-json laser_self_trigger/<moduleid>_rows_c15_<date>/rows.json` (step
    5a): each row's fitted Y center, all rows at the rows scan's Z. `--z <mm>`
    uses another Z for every row. Every row in `--rows` must have a fit;
    otherwise list only the fitted rows.
  - `--tilt-json …/yz_diagnostics.json` (step 5b): each row's fitted Y, with Z
    on the fitted tilt line; `--z-source apex` uses each pixel's own best Z instead.
  - `--r0-y <Y> --z <Z>` (no scan file): the step-3 r0c15 midpoint, then fixed
    1.3 mm steps, so row r sits at `Y + r × 1.3`, every row at Z. `--pitch`
    changes the step and `--direction -1` steps toward smaller Y. Nothing checks
    that the spots are centered on the pixels; `--dry-run` lists them. A row
    whose spot falls outside `--y-min/--y-max` stops the run before any hardware
    is touched; limit `--rows` if needed.
- `mip_resolution.json` records where the spots came from in `spot_source`.
- `--tune-guess` sets where the TUNE search starts (96.4 suited module 667's
  column 15). Later pixels start from the previous result. `--rows` and `--cols`
  limit the set (default all 16 rows, columns 15 14 13).
- Outputs are `resolution_map.png`, `tot_map.png` and `tune_map.png` (16×16
  heatmaps), `mip_summary.png`, and `mip_resolution.csv` with one line per
  pixel. Hatched pixels did not reach TOT 100 ± 2.5.
- 48 pixels take about 45 min to 1.5 h.
- Details and the module 667 result: [docs/laser_mip.md](../docs/laser_mip.md).

### Step 5: Y-Z scan and per-pixel positions (`rows`, then `yz`)

#### 5a. Y center of every row

This is the step-3 scan for all 16 rows. Each window starts 1.3 mm from the
previous row's fitted center.

```bash
.venv/bin/python -m laser_daq rows <common options> \
  --first-center <r0c15 midpoint Y> --z <center_z_mm> --tune 90 \
  --y-min 0 --y-max 59.8 \
  --output-dir laser_self_trigger/<moduleid>_rows_c15_<date>
```

`--rows` defaults to 0 through 15, with `--first-center` as row 0. On module 667
Y increases with row; use `--direction -1` if your mounting runs the other way.
The scan takes about 30 min. In `rows_centers.png` the centers should lie on a
line with a pitch near 1.3 mm (module 667: 1.296 mm/row).

#### 5b. Y-Z map of every pixel

`yz` scans a 21×21 grid per pixel (±1 mm in Y around its row center, ±1 mm in
Z, 0.1 mm steps), one pixel at a time:

```bash
.venv/bin/python -m laser_daq yz <common options> \
  --rows-json laser_self_trigger/<moduleid>_rows_c15_<date>/rows.json \
  --z-center <center_z_mm> --tune 90 --duration 1 \
  --output-dir laser_self_trigger/<moduleid>_yz_c15_<date>
```

Each point takes about 2.4 s, so 16 pixels take about 5 h. The scan re-measures
the first row every 147 points to track drift.

#### Where the per-pixel positions are

| File | Contents |
|---|---|
| `rows.json` (5a) | `pixels[i].fit.center_y_mm`: each row's Y center at the fixed Z; `pitch_fit`: row pitch |
| `yz_diagnostics.json` (5b) | `local_peak_fits`: each pixel's best `y_mm`, `z_mm`, peak `mean_tot`, `extrapolated` flag; `apex_z_vs_y`: tilt slope dZ/dY and angle. Step 4 reads this file through `--tilt-json`. |
| `angle_fit.json` (5b) | Positions from three fits (maximum bin, full paraboloid, Gaussian⊗pixel) and their Z-vs-Y lines |
| `mean_tot_per_pixel.png`, `mean_tot_combined_max.png`, `yz_diagnostics.png` | Maps with the fitted positions marked; tilt plot |

To print the positions:

```bash
.venv/bin/python -c '
import json
d = json.load(open("laser_self_trigger/<yz run>/yz_diagnostics.json"))
for f in d["local_peak_fits"]:
    print(f["pixel"], round(f["y_mm"], 3), round(f["z_mm"], 3), round(f["mean_tot"], 1), f["extrapolated"])
print("dZ/dY", d["apex_z_vs_y"]["slope"], "angle", d["apex_z_vs_y"]["angle_deg"])'
```

Every best Z should fall inside the Z window (`extrapolated` False). A peak on
the window edge means its fitted position is a guess beyond the data; rerun
with a shifted `--z-center`. On module 667 the best Z fell from 9.906 (r0c15) to
9.744 mm (r15c15), dZ/dY = −0.0086 (−0.49°). Details:
[docs/laser_yz.md](../docs/laser_yz.md).

### Optional: set the TUNE by hand (`tune`)

Steps 2, 3 and 5 run at TUNE 90, and `mip` finds each pixel's own TUNE. To find
the TUNE for mean TOT ≈ 100 on one pixel yourself (higher TUNE means less light):

```bash
.venv/bin/python -m laser_daq tune <common options> \
  --row 0 --col 15 --position <Y> --z <Z> \
  --values 100 98 96 94 92 90 88 86 84 82 80 --duration 2 --no-analysis \
  --output-dir laser_self_trigger/<moduleid>_tune_r0c15_<date>
```

Read mean TOT per TUNE with the step-3 snippet, then repeat in 0.1 steps across
the bracket. Module 667's r0c15 gave 96.4. Keep `--duration 2`: a 10 s point at
about 16 kHz overflowed the FIFO.

## Running long scans

Ctrl-C is safe. On every exit the scan stops triggers, turns off pixel
trigger and readout paths (DACs to 1023) and closes ports. Y, Z and TUNE stay
where they were. Nothing is homed or parked, and emission is left as it was.

`locate` and `yz` accept `--resume` with the same command and output directory,
and keep completed points. `rows`, `tune` and `mip` cannot resume; rerun them
into a new directory.

A scan stops when emission is off, an axis is not homed, enabled or stationary,
a point times out, FIFO words are lost, or the writer or analysis fails. The
failing point is marked incomplete and earlier points are kept.

To redraw the plots without hardware:

```bash
.venv/bin/python -c 'from laser_daq.yz import plot_maps; plot_maps("laser_self_trigger/<yz run>")'
.venv/bin/python -c 'from laser_daq.mip import plot_mip; plot_mip("laser_self_trigger/<mip run>")'
```

## Other commands

```bash
# One point at a fixed Y and TUNE
.venv/bin/python -m laser_daq acquire <common options> --row 0 --col 15 \
  --position 38.33 --tune 96.4 --output-dir laser_self_trigger/<name>

# Y sequence: start included, stop excluded; negative --step for descending
.venv/bin/python -m laser_daq position <common options> --row 0 --col 15 \
  --start 37.3 --stop 39.4 --step 0.1 --tune 96.4 --output-dir laser_self_trigger/<name>
```

`tune` without `--values` runs `--start 96 --midpoint 80 --end 0`: 1% steps
above the midpoint, then 5% steps, then the end value. Without `--position` it
reads the pixel position from `outputs/<moduleid>/pixel_positions.json`, which
must carry a `measured_at` newer than the last homing
([docs/laser_homing.md](../docs/laser_homing.md)).

`qc` is the older four-row centering run (r3 down to r0) written for module 667
([docs/laser_qc.md](../docs/laser_qc.md)). The wrappers `laser_acquire.py`,
`position_y_scan_v2.py` and `tune_scan_v2.py` call the same code as `acquire`,
`position` and `tune`. `--help` on any command lists every option.

## Reference

### How long each point records

In event mode (the default for `acquire`, `position` and `tune`), a point
records until the hardware `EVENT_CNT` reaches `--max-events` (default 20,000),
or fails after `--timeout` (default 180 s). The target is a minimum, and counter
polling can overshoot it. At about 240 events/s, 20,000 events take about 83 s.

In duration mode (`--duration S`), a point records for S seconds whatever the
rate. `yz` and `z` default to 1 s so that dark bins finish, and a duration run
can record zero events. Set `--timeout` at least as large as the duration.

Timeouts, writer failures, hardware errors, a nonempty final FIFO or new lost
FIFO words make a point incomplete and stop the scan. An event-target run with
no selected-pixel hits also fails. Chunks flagged by the decoder are kept and
marked `quality_flagged`, and do not stop the scan. "Complete" means the
acquisition finished as specified; it says nothing about decoding errors.

### Motion checks

- Every target is validated before any device opens: it must be finite with
  0 ≤ Y < 100 mm (X < 97.5 mm; `TRAVEL_MAX_MM` in `motion_safety.py`). The
  whole point list is checked up front, including points late in a scan.
- Each move is also checked against the live X/Y position so its path never
  enters the keep-out corners (50 ≤ X ≤ 90 with Y ≥ 90, or X ≥ 90 with Y ≥ 75).
- Y moves and trigger starts require X and Y homed, enabled, stationary and at
  5 mm/s. Z scans also require the lab jack homed. A move is skipped if the
  readback is within one count (1/409600 mm) of the target. The final readback
  must agree within 0.001 mm and is recorded.
- TUNE runs from 0 to 100 in 0.1 steps and is set and read back through
  `pilas_controller.py`. The stage is on `/dev/ttyUSB0` by default; the lab jack
  and PILAS are auto-detected (or set `--labjack-port`, `--pilas-port` or
  `PILAS_PORT`).
- All of these are software checks on commands and readbacks. There is no
  physical interlock: beyond them, only the hardware end switches stop
  over-travel.

### Output of each point

Each scan directory holds a scan manifest (`scan.json`, or `yz_scan.json`,
`rows.json`, etc.) and one directory per point:

```text
point_0000_tune90_r4c15_49.542145260mm_selected/
    point.json                  # requested and readback position, TUNE, Z, status
    summary.json                # totals, hitmap, timings, lost words, quality flags
    events.root                 # Events tree, v12 schema
    chunks.jsonl                # per-chunk summaries (non-empty chunks)
    chunk_*_BAD.pkl             # only for flagged chunks
    raw32.dat                   # only with --save-raw-dat
    analysis.log, analysis_job.json, double_pulse_plots_*/   # unless --no-analysis
```

- `events.root` keeps v12's field names, types, values and record order. It is
  written as `events.partial.root` and renamed only after a clean close; partial
  files are never analyzed.
- `summary.json` uses a versioned schema that differs from v12. Per-chunk
  details are in `chunks.jsonl`, with `pixel_hits` in place of the full 16×16 map.
- Analysis (unless `--no-analysis`) uses the original script and cuts: 125 ns
  gap, CAL (160,200), TOT (0,300), TOA (0,1000), |ΔTOT| ≤ 5, selected pixel. The
  scan waits for all analysis jobs before finishing.
- Mean TOT everywhere in this package uses selected-pixel hits with
  160 < CAL < 200 and 0 < TOT < 300, both pulses combined.

### Performance options

You rarely need these. Defaults are in brackets.

- `--batch-records` [1000] sets records per ROOT write. `--flush-interval` [1 s]
  flushes a smaller pending batch.
- `--writer-queue-size` [8] sets how many chunks can wait for the writer. A full
  queue blocks acquisition, and `--writer-queue-timeout` [10 s] stops the point
  if the writer cannot keep up, so data are never silently dropped.
- `--read-interval` [0.002 s] sets FIFO polling, backing off to
  `--idle-max-interval` [0.02 s] while the FIFO is empty. `--counter-interval`
  [0.05 s] sets event-counter polling.
- Writer and acquisition timings overlap; use `wall_seconds` and
  `trigger_seconds` for elapsed time.

### Code layout

`dy_laser_self_trigger_standalone_v12.py` must stay in the repository. This
package imports its setup, decoding, event-building and schema helpers without
calling its `main()`. Only selected-pixel acquisition is supported here; v12's
all-pixel, burst and hitmap modes are not.

| File | Responsibility |
|---|---|
| `cli.py` | Command-line options and `--dry-run` planning |
| `config.py` | Validated settings and points |
| `session.py` | One board/module setup per scan; sole owner of hardware commands; persistent stage, lab jack and PILAS connections |
| `acquisition.py` | Stopping policy, FIFO polling, final drain, quality and timing summaries |
| `root_writer.py`, `output.py` | Typed ROOT writer, bounded queue, atomic publication of `events.root` |
| `analysis.py` | Background analysis subprocess (300 s timeout, checked exit codes) |
| `scan.py` | Point sequences: validation, metadata, hardware reuse |
| `locate.py`, `rows.py`, `yz.py`, `mip.py`, `qc.py` | The multi-step scans above |

The main thread makes every KCU, FIFO, stage and PILAS call; the writer thread
and analysis subprocess never touch hardware. Hardware and trigger setup run
once per scan. At every point the scan stops and checks the trigger gate,
checks stage status and position, sets and reads back TUNE, resets the FIFO and
event counter, and checks trigger readiness.

### Tests

These run offline and open no hardware:

```bash
.venv/bin/python -m unittest discover -s tests -p 'test_laser_*.py' -v
.venv/bin/python -m unittest discover -s tests -p test_motion_safety.py -v
```

On a 19,998-event file, the typed ROOT writer took 0.22 s against 24.9 s for
v12's writer, with identical fields, types and order. This measures the writer
alone; whole runs are not that much faster
(`laser_self_trigger/refactor_validation_r4c15_tune90_20260915/benchmark.json`;
reproduce with `benchmark_laser_output.py`).
