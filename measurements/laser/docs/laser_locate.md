# Locating the lit column-15 pixel

`python -m laser_daq locate` finds which column-15 pixel the laser hits, by
rastering Y (stage channel 1) and Z (lab jack) and testing rows one at a time.
Laser emission must already be on (a person turns it on at the controller;
software never does), and is checked before every trigger start and after every
count probe. X is not moved. All axes must pass the usual locks (enabled, homed, 5 mm/s for
X/Y; homed lab jack) before any motion or trigger start.

```bash
python -m laser_daq locate \
  --baseline-yaml ../../module_test_sw/results/667/2026-09-14-15-25-57/module_667_etroc_1_baseline_auto.yaml \
  --y-min 0 --y-max 59.8 --z-start 0 --z-stop 10 --prefilter --tune 90 \
  --output-dir laser_self_trigger/locate_review --dry-run
```

`--y-min/--y-max` must be a physically checked cable-clear interval.
The default step is 0.65 mm, half the 1.3 mm ETL LGAD pixel pitch (the measured
row spacing in `docs/laser_yz.md`), so every pixel gets at least two samples per
axis. Axes include the stop value even when it is not a whole number of steps.
The raster runs Z in the outer loop, with Y alternating direction each row.

## Per-pixel test

At each position only one column-15 pixel is enabled at its baseline + offset
threshold; every other pixel is at DAC 1023 with trigger and readout paths off.
The test counts hardware self-triggers (`EVENT_CNT`) for `--probe-seconds`
(default 0.2 s). FIFO data are discarded unread: no decoding or ROOT output, so
a probe costs about 0.5 s (0.31 s to select the pixel, 0.21 s to count) instead
of a 2.5 s acquisition. `--min-counts` (default 20) counts as signal; dark counts
were 0 on all 16 rows during the October 28, 2026 stationary check.

`--prefilter` first counts with all requested rows enabled together and tests
rows singly only where that sees signal. The all-row selection (2.3 s to write)
is kept across dark positions. Counting does not read the FIFO, so the
simultaneous-pixel FIFO overflow seen in QC acquisitions does not apply.
Which pixel is lit is still decided one pixel at a time.

## Centering and early exit

By default, the first position with a lit pixel ends the raster. With only the
brightest lit pixel enabled, the scan sweeps Y over ±1.3 mm at `--center-step`
(default 0.1 mm), then Z at the Y center, within the requested limits. A side
whose falling edge is not reached is extended by another 1.3 mm, at most twice.
Each center is the midpoint of the contiguous region at or above half the peak
rate, with edges interpolated between samples; a region still reaching a sweep
end is flagged unbracketed. The stage then moves to the center, takes a
confirming count, and is left there. `--full-scan` disables early exit.
`locate_center.png` plots both sweeps with their edges and center.

`--center-at Y Z` skips the raster: it tests the rows at that position and
centers on the brightest lit one (a new output directory; not resumable).

At TUNE 90 the count saturates (about 19.3 kHz) wherever any part of the beam
overlaps the pixel, so the lit region is the pixel widened by the effective beam
size, not the pixel itself. Its midpoint is the pixel center for a symmetric
beam. On 2026-10-28, r0c15 was found at Y = 37.7, Z = 9.1 mm after 1,361
raster positions (Z 0–12 mm, Y 0–59.8 mm), and centered at
Y = 38.330, Z = 9.925 mm, with lit half-max widths of 2.71 mm (Y, swept at
Z = 9.624) and 2.12 mm (Z). The low Y edge moved from 37.42 to 36.97 mm between
sweeps at Z = 9.1 and 9.624, so the lit region is not an axis-aligned rectangle.
Artifacts: `laser_self_trigger/locate_c15_20261028_emission/` (raster) and
`laser_self_trigger/locate_c15_20261028_center_r0c15/` (centering).

## Output

`locate.json` holds every position's commanded and readback Y/Z and per-row
counts and rates, a per-pixel summary (lit positions, peak, count-weighted
centroid), and any centering sweeps and result. It is checkpointed every 30 s
and on exit, including failures. To continue an interrupted scan (Ctrl-C saves
every completed position), rerun the same command with `--resume` and the same
`--output-dir`. Completed positions are skipped; any changed setting, TUNE or
probe option is refused, as is resuming a finished scan. The Y/Z limits may
change (e.g. a higher `--z-stop`) only if every measured position is still in
the new grid; the change is recorded in `grid_changes`. `locate.png` shows the maximum rate over rows
and which row produced it, with the brightest raster point and the half-max
center marked. On exit triggers stop and all pixel DACs return to 1023.

## MIP-equivalent TUNE for r0c15 (2026-10-28)

At the r0c15 center (Y = 38.330, Z = 9.925 mm), mean TOT (same CAL/TOT cuts,
both pulses) falls steeply with TUNE near 96–98% and flattens below 94%
(122–131). `python -m laser_daq tune --position 38.330001 --z 9.925012
--row 0 --col 15 --duration 2 --no-analysis` scanned TUNE 100→80 in 2% steps,
then 97.5→95.5 in 0.1% steps. Mean TOT = 100 lies at TUNE 96.36 (linear fit,
−17.2 TOT per %, 12 points, 0.43 RMS) / 96.38 (interpolation); the controller
setting is **96.4%**. Repeats at 96.4 gave 99.61 (scan), 99.69 (10 s) and
101.60 (30,000 events): about ±1 TOT, ±0.06% TUNE, run to run.

A 10 s acquisition at about 16 kHz overflowed the FIFO (81,329 lost words) and
was marked incomplete; 2 s points and a 30,000-event target completed cleanly.
Results: `laser_self_trigger/tune_mip_r0c15_fine_20261028/mip_tune.json/.png`
(with the coarse scan and both confirmations).

## Row-by-row Y scans of column 15

`python -m laser_daq rows` scans each column-15 row in Y only, at a fixed Z, with
the QC window and fit (`laser_daq/qc.py`): 21 points, ±1 mm in 0.1 mm steps,
then a quadratic to mean TOT within 0.5 mm of the maximum (≥5 points, negative
curvature, R² ≥ 0.9, bracketed peak). The first window is centered on
`--first-center`; each later one on the previous fitted center ± 1.3 mm
(`--direction`). Only one pixel is enabled at a time.

```bash
python -m laser_daq rows \
  --baseline-yaml ../../module_test_sw/results/667/2026-09-14-15-25-57/module_667_etroc_1_baseline_auto.yaml \
  --first-center 38.330001 --z 9.925012 --tune 96.4 --y-min 0 --y-max 59.8 \
  --decode-mode merge-low-high --output-dir laser_self_trigger/rows_review --dry-run
```

Each position is first checked with a 0.2 s trigger count. Positions reaching the
event target (default 20,000) within half the timeout (default 20 s for `rows`)
get an event-target acquisition; slower, lit edge positions get a 5 s timed
acquisition (`mode` in the samples); dark positions are recorded unacquired.
A dark or unfittable row is recorded with its error and the next window uses
the nominal pitch. Outputs: `rows.json`, `rows_mean_tot.png` (all rows),
`rows_mean_tot_grid.png` (per pixel with fit) and `rows_centers.png`
(centers vs row with a linear pitch fit).

### Result, 2026-10-28 (TUNE 96.4, Z = 9.925 mm)

All 16 rows fitted (R² 0.979–0.995, 11 fit points each), in 27.6 minutes:
`laser_self_trigger/rows_c15_tune96p4_20261028_v2/`. Centers increase with row
at **1.2964 mm/row** (linear fit, 15 µm RMS residual; spacings 1.243–1.329 mm),
from Y = 38.404 mm (r0c15) to 57.864 mm (r15c15). Peak mean TOT is 100.1 for
r0c15 (where TUNE 96.4 was set) but 79–95 for the other rows, so the MIP TUNE is
pixel-dependent at this level. Many points carry per-chunk frame-QC flags
(`quality_flagged`), retained under the existing DAQ policy; every acquisition
completed with no lost FIFO words. A first attempt
(`rows_c15_tune96p4_20261028/`) stopped when an edge point (about 590 Hz)
could not reach 20,000 events within the timeout, which motivated the low-rate rule.

