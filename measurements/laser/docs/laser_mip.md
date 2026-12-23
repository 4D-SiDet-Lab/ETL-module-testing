# MIP-matched resolution along the Y–Z tilt (columns 15, 14, 13)

`python -m laser_daq mip` measures each pixel's timing resolution at a laser
intensity giving **mean TOT 100** (the MIP-equivalent level used for r0c15 in
`docs/laser_locate.md`). Emission must already be on; software never switches it.

```bash
.venv/bin/python -m laser_daq mip \
  --baseline-yaml results/667/2026-09-14-15-25-57/module_667_etroc_1_baseline_auto.yaml \
  --tilt-json laser_self_trigger/yz_c15_all_tune96p4_20261028/yz_diagnostics.json \
  --y-min 0 --y-max 59.8 --decode-mode merge-low-high \
  --output-dir laser_self_trigger/mip_c15_c14_c13_review --dry-run
```

## Positions: from a Y scan or along the measured tilt, X never moves

Give exactly one spot source:

- `--rows-json …/rows.json` (a `laser_daq rows` Y scan): each row's fitted
  mean-TOT Y center, with every row at that scan's single Z (`--z` overrides
  it). No tilt is applied. Every requested row needs a fit.
- `--tilt-json …/yz_diagnostics.json` (a `laser_daq yz` scan): for each row
  r0–r15 the laser goes to the column-15 pixel's local-apex Y, with Z on the
  fitted apex Z-vs-Y line (dZ/dY = −0.0086, Z from 9.905 mm at r0c15 to
  9.738 mm at r15c15; `--z-source apex` uses each pixel's own apex Z instead).

- `--r0-y <Y> --z <Z>` (no scan file): row r goes to `Y + direction × r × pitch`
  (default pitch 1.3 mm, `--direction 1`), every row at Z. The step counts from
  row 0, so `--rows 4 5` still lands on r4 and r5. The nominal pitch is assumed,
  not measured: module 667's fitted pitch was 1.296 mm, so the error builds up to
  about 0.06 mm by r15.

`mip_resolution.json` records the source in `spot_source` (`kind` `rows`, `yz`
or `pitch`); `tilt` stays set only for `--tilt-json`. Only Y (channel 1) and the lab jack move, once per row. X is
read at the start and end (`x_readback_mm`, `x_unchanged`) and never commanded.

At that spot, rows `r{row}c15`, `r{row}c14` and `r{row}c13` are measured in turn
by **changing only thresholds**: exactly one pixel is enabled (baseline + DAC
offset, trigger/readout path on), every other pixel is at DAC 1023 with its
paths off. Column 14/13 signal comes from light reaching them through column 15.

## TUNE search per pixel

TUNE attenuates (higher TUNE, less light, lower TOT). The metric is the existing
one: mean TOT of selected-pixel hits, CAL (160,200), TOT (0,300), both pulses.
Each search point is a 0.2 s trigger count (dark if < 20 counts, no acquisition)
then a 2 s timed acquisition (`--search-duration`); ≥ 100 accepted hits are
required for a usable mean.

1. **Start** at the previous row's TUNE for that column (column 14/13 start from
   this row's column 15/14 result; r0c15 from `--tune-guess`, default 96.4).
2. **Coarse** 2% steps (`--coarse-step`) up or down until mean TOT crosses 100.
   After three steps down without a crossing, TUNE 0 (full intensity) is checked:
   if even TUNE 0 is below 100 the pixel is **unreachable**. Extra points every
   10% are then taken only to draw the attainable curve.
3. **Fine** 0.2% steps (`--fine-step`) across the 2% bracket.
4. **Fit**: a line through the points within ±0.6% of the interpolated crossing
   gives the TUNE for TOT 100, rounded to the controller's 0.1%.
5. **Confirm** with the normal event target (20,000 events; a 60 s timed
   acquisition if the probed rate cannot reach it in half the timeout). If the
   mean TOT is off by more than 2.5 (`--tot-tolerance`), TUNE is corrected along
   the fitted slope, up to three acquisitions (`--max-confirm`). The attempt
   closest to 100 is kept. One 0.1% TUNE step is about 1.7 TOT on column 15.

A pixel is **MIP-matched** when its kept 20,000-event acquisition is within the
tolerance. This includes a pixel the short search runs called unreachable: it
still gets a confirming acquisition at TUNE 0 if it has any signal, and that
higher-statistics TOT decides. Pixels outside the tolerance are hatched on the
maps.

## Resolution

The kept acquisition of every pixel is analyzed in the background with the
existing script and cuts (`laser_daq/analysis.py`, 125 ns pulse gap). Resolution
follows the existing convention (`resolution_vs_position.py`): pixel σ =
fine ΔTOA clipped-core σ / √2, using `pixel_sigma_ps` when present. An analysis
failure (for example no timing pairs at low statistics) is recorded on the
pixel instead of stopping the scan.

## Outputs

- `mip_resolution.json`: settings, tilt, spots, and for every pixel all search
  samples, bracket, fit, confirming attempts, kept acquisition and resolution;
  checkpointed after every point. `mip_resolution.csv` is a one-line-per-pixel table.
- `resolution_map.png`, `tot_map.png`, `tune_map.png`: 16×16 maps in the
  threshold/noise-width style (`ts_parser.py`). MIP-matched pixels are colored;
  measured but unmatched pixels are hatched with their value in parentheses.
- `tune_scans_c15.png`, `tune_scans_c14.png`, `tune_scans_c13.png`: per-column
  4×4 grids of mean TOT vs TUNE (search points by stage, fit line, 100 ± 2.5
  band, confirming acquisitions as stars, chosen TUNE dashed), and
  `tune_scans/tune_scan_r*c*.png` with the full-range and zoomed views per pixel.
- `mip_summary.png`: MIP TUNE, mean TOT and resolution vs row per column.
- `r{row}c{col}/NNN_{search,final}_tune*/`: normal `run_scan` point directories
  (`events.root`, summaries, and the analysis output for the kept acquisition).

Regenerate plots without hardware:

```bash
.venv/bin/python -c 'from laser_daq.mip import plot_mip; plot_mip("laser_self_trigger/<run>")'
```

Expected time: about 1–1.5 min per column-15/14 pixel and about 1 min per
unreachable column-13 pixel, so roughly 1–1.5 h for all 48, plus timed 60 s
confirmations for any slow pixels.

Offline tests: `.venv/bin/python -m unittest tests.test_laser_mip -v`.

## Result: module 667, columns 15/14/13 (2026-10-30)

`laser_self_trigger/mip_c15_c14_c13_20261030/`: all 48 pixels in 43.1 min,
complete, every resolution analysis succeeded, X read 0.000 mm at start and end
(`x_unchanged`). Every kept acquisition reached the 20,000-event target.

- **Column 15**: TOT 100 at TUNE 95.4–96.5 (r0c15 96.5, consistent with the
  96.4 of 2026-10-28); slope −13 to −26 TOT/%. Resolution 23.3–29.1 ps.
- **Column 14**: TOT 100 at TUNE 80.5–90.4 (about 6–15% more light than c15).
  Resolution 16.9–27.4 ps, mostly 21–23 ps.
- **Column 13**: contrary to expectation, TOT ≈ 100 is reachable at full
  intensity. 10 rows bracketed it (TUNE 3.5–27.5; the TOT-vs-TUNE curve is very
  flat there, about −0.4 TOT/%, so the TUNE value is loose but the TOT is not).
  Rows 5, 6, 7, 11, 12, 14 never bracketed it in the 2 s search runs, but their
  20,000-event runs at TUNE 0 gave TOT 97.9, 94.8, 98.8, 99.4, 99.8, 100.1. All
  but **r6c13** are within ±2.5 and count as matched (15/16), so r6c13 is the
  only hatched pixel. Resolution 21.6–24.8 ps where valid.
- **r12c13** (37.7 ps) is not a valid resolution: its fine ΔTOA has two
  populations about 0.76 ns apart and the clipped-core fit covers only one. It
  is TOT-matched, so it is colored on the resolution map and sets the top of
  its color scale.

Column 15, the pixel directly under the laser, has the worst resolution and the
fewest timing pairs (5.3–8.0k of 20k events vs 9–11k for c14/c13) at the same
mean TOT. The cause is not established by this scan.
