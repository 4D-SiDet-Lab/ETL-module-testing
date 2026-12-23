# Lab jack Z and four-pixel Y–Z scans

Home the lab jack explicitly with `python labjack_controller.py --home`.
Homing history is saved in `labjack_homing.json`, but motion and acquisition use
the live controller status. `--inspect` remains available before homing.
The MLJ150/M completed homing on October 1, 2026; a subsequent live inspection
confirmed homed, stationary, enabled, fault-free, and Z = 0.000 mm.
Z is nominal travel from the fully compressed home position.

From the `laser/` folder, with the hardware environment from `setup.sh`:

```bash
python -m laser_daq yz \
  --baseline-yaml ../../module_test_sw/results/667/2026-09-14-15-25-57/module_667_etroc_1_baseline_auto.yaml \
  --center-r3 46.867 --row-spacing 1.3 --half-width 1 \
  --z-start 0 --z-stop 2 --step 0.1 --tune 90 --duration 1 \
  --decode-mode merge-low-high \
  --output-dir laser_self_trigger/yz_scan_review --dry-run
```

Remove `--dry-run` to acquire. The PILAS port must be present. Both Y and Z
must be homed, enabled and stationary before either axis moves, and both are
checked again before acquisition starts. Homing is never automatic in a scan.
Triggers stop during motion and TUNE changes. All four pixels are measured
separately to avoid the observed simultaneous-pixel FIFO overflow. On exit,
triggers stop, pixel trigger/readout paths are disabled, and ports close.

The default Y centers are 46.867, 45.567, 44.267 and 42.967 mm for rows 3 to 0.
Only the r3 center is from the recent documented measurement; the others use
nominal 1.3 mm row spacing. Each scan covers center ±1 mm and Z = 0–2 mm.
Both endpoints are included: 21×21 positions per pixel, 1,764 total. The Y
direction alternates at each Z level to reduce motion. Default acquisition is
one second per position so bins without hits finish normally.

For a Z-only scan at a fixed Y, use `python -m laser_daq z --position 46.867`
with the same baseline/output options, `--start 0 --stop 2 --step 0.1` and
`--row 3 --col 15`. Z endpoints are inclusive.

Each point retains raw event ROOT data, acquisition checks and commanded/readback
positions. A background worker extracts mean TOT, checkpoints `yz_scan.json`,
and launches map rendering in a separate process while the hardware owner
acquires subsequent points. Rendering therefore does not share the acquisition
thread's Python interpreter lock. The worker reads
only closed ROOT files. The queue allows eight outstanding tasks; acquisition
waits only if that queue fills, and analysis errors abort the run. Final cleanup
stops hardware before draining the worker and publishing final plots.
The metric matches the existing scans: selected-pixel hits with
160 < CAL < 200 and 0 < TOT < 300, combining both pulses, in TOT code units.
No-hit bins are missing values rather than zeros.

Outputs include individual `mean_tot_r*c15.png` files, the four-panel
`mean_tot_per_pixel.png/pdf`, `mean_tot_combined_max.png/pdf`, and ROOT TH2
histograms in `mean_tot_maps.root`. All bins are 0.1×0.1 mm and centered on the
sample positions; inclusive endpoint centers extend the displayed edges by
0.05 mm beyond the commanded range. The combined map takes the maximum of the
per-pixel means in each common physical Y/Z bin, without pooling hit counts.

`angle_fit.json` fits Z versus Y through the highest mean-TOT bin for each
pixel, requiring at least 100 accepted hits at each selected maximum. It reports
the slope, `atan(dZ/dY)` angle, residuals and a standard error with a bin-size
floor. Boundary peaks or tied maxima are flagged because they limit the angle
inference. A measured ridge angle can also reflect optical alignment. Missing
pixel signal prevents the four-point fit. Partial maps retain an incomplete
label if acquisition stops early.

The combined plot also overlays cyan diamonds at the apex of a separate full
2D paraboloid fitted to each pixel's mean-TOT map, and a cyan line through the
four apexes. These are
unweighted least-squares fits to bins with at least 100 accepted hits, using
`mean_tot = c0 + c1*u + c2*v + c3*u^2 + c4*u*v + c5*v^2`, where `u` and `v`
are centered Y and Z coordinates. The cross term allows rotated curvature.
Sparse or rank-deficient fits and surfaces without a stable concave maximum
are excluded from the apex line. Apexes outside the fitted data range are
retained and explicitly labeled as extrapolated.

`angle_fit.json` retains the original sampled-maximum fit and adds `apex_fit`,
including each paraboloid's coefficients, covariance, residuals, apex position
and extrapolation flag, and the apex-line slope and angle. Apex uncertainties
use the quadratic residual covariance, propagated through the stationary-point
solution. The apex-line slope error is the larger of the line-residual error
and propagated apex-position errors (including Y/Z covariance). Unlike the
sampled-bin fit, it has no bin-width floor because it interpolates a continuous
surface. These errors assume independent, equal-variance bin residuals and
do not account for departures from a quadratic or hardware systematics.

The primary per-pixel overlays now use a Gaussian convolved with a finite pixel
window (two step edges) in each axis. For one coordinate, the shape is
`P(x) = Phi((x-c+w/2)/sigma) - Phi((x-c-w/2)/sigma)`, where `Phi` is the standard
normal CDF. The 2D model is `baseline + amplitude * P(Y)/P(cY) * P(Z)/P(cZ)`.
All eight parameters are fitted independently per pixel: nonnegative baseline
and peak amplitude, Y/Z center, Y/Z full pixel widths, and Y/Z Gaussian sigmas.
Widths and sigmas are effective projected widths in commanded coordinates;
this assumes an axis-aligned, separable surface and a linear mean-TOT response
to overlap. It does not impose a known pixel size or laser width.

Five initial width/center choices test fit ambiguity. Numerical guards allow
centers within ±3 fitted-data spans of the mean coordinates, pixel widths from
0.001 to 8 spans, and Gaussian sigmas from 0.0025 to 2 spans. Amplitude is limited
to 20 times the maximum accepted mean TOT. These guards are saved in the JSON
and are not physical width measurements. Fits within 0.01% of the best residual
SSE are treated as equivalent; the least extrapolated is displayed as a
representative. The range of their centers diagnoses ambiguity, not a confidence
interval. Local covariance is reported only for a full-rank scaled Jacobian.

`angle_fit.json` adds `gaussian_step_fit.surfaces` with fitted parameters,
residuals, local errors when available, equivalent-center ranges and constraint
flags. A center-line fit requires all four centers to pass the diagnostics:
full numerical rank, local center errors below a quarter of each scanned span,
equivalent-center spread below a tenth of each span, and no center/width/sigma
at a numerical bound. Widths are flagged unconstrained if their errors exceed
half their values, the Jacobian is rank deficient, or a width hits a bound.
These are conservative diagnostic criteria, not confidence tests.
Magenta contours and representative centers appear on the per-pixel maps;
magenta centers are also shown beside the maxima and paraboloid apexes on the
combined map. A magenta center line appears only when the centers are constrained.
`mean_tot_gaussian_step_profiles.png/pdf` shows measured-versus-fitted slices
through each pixel's highest qualifying bin.

To continue an interrupted grid, repeat the same command and output directory
with `--resume`. Saved bins are retained; missing bins are acquired into new
segment directories without overwriting the interrupted attempt. The grid and
settings, TUNE and baseline contents must match. Both axes must still pass the
live homing checks. Final FIFO draining requires two empty readbacks separated
by a short wait, allowing late words from the trigger/data pipeline to be saved;
the settling check is bounded to one second and fails rather than silently
discarding a nonempty FIFO.
After the next point's FIFO reset, stale pre-run words are drained with triggers
stopped and the same empty-readback check. Their raw32 word count (including
fixed-block padding) is recorded in the acquisition summary separately from
measured data.
If a stale word arrives during readiness queries, the final start-state check
drains it with triggers still stopped and requires an empty readback again before
enabling acquisition. Persistent nonempty state still aborts the point.
Timed scans accept correctly decoded header/trailer events without pixel hits
as no-signal bins. Streams with neither data nor valid event framing still fail
the decoding guard. Event-target runs still require selected-pixel hits.

Regenerate plots without hardware:

```bash
python -c 'from laser_daq.yz import plot_maps; plot_maps("laser_self_trigger/yz_scan_review")'
```

## Completed four-pixel run

`laser_self_trigger/yz_grid_r3to0c15_20261002/` contains all 1,764 requested
positions and 14,765,314 hits passing the CAL/TOT cuts. `validation.json` checks
unique grid coverage, readback tolerances, published ROOT files, stopped triggers,
empty end-of-acquisition FIFOs, zero recorded FIFO word loss, and exact agreement
between ROOT map values and checkpointed means. It also retains frame QC counts:
1,494 points carry per-chunk frame-count/content flags; 600 have unequal total
header/trailer counts. These flags are not removed by the mean-TOT calculation.
Selected-pixel and CAL/TOT filtering exclude unselected/out-of-range hits, but
the frame flags should be considered when using these data beyond these maps.

The mean-TOT maxima are:

| Pixel | Y (mm) | Z (mm) | Mean TOT code |
| --- | ---: | ---: | ---: |
| r3c15 | 46.767 | 0.0 | 128.305 |
| r2c15 | 45.567 | 0.0 | 130.366 |
| r1c15 | 44.367 | 0.0 | 130.388 |
| r0c15 | 42.967 | 0.0 | 129.600 |

The requested four-peak line has slope 0 and angle 0°. All maxima lie on the
compressed Z boundary, so this scan does not establish the module's true tilt;
the peak positions could lie below the accessible range. The graph marks this
limitation rather than presenting the fitted angle as a resolved alignment.
The full-paraboloid comparison gives these apexes:

| Pixel | Fitted apex Y (mm) | Fitted apex Z (mm) |
| --- | ---: | ---: |
| r3c15 | 46.88218 | -0.04392 |
| r2c15 | 45.57984 | -0.05058 |
| r1c15 | 44.30264 | -0.05134 |
| r0c15 | 42.96455 | -0.00344 |

The apex-line slope is -0.00934 ± 0.00810 mm/mm, corresponding to
-0.535° ± 0.464° (1σ, conditional on the quadratic model). It does not resolve
a nonzero slope at 95% using the four-point fit's two residual degrees of
freedom. All four apexes extrapolate below the measured Z range, so this result
also remains dependent on the assumed surface shape outside the scan.
The free-width Gaussian–pixel fit converges for each pixel, with map residual
RMS values of 7.07, 7.24, 7.19 and 6.99 TOT codes for rows 3 through 0.
It retains visible shape mismatch in the profile slices. None of the centers
passes the constraint diagnostics: the Z data cover only the falling edge,
allowing center and pixel width to trade off. Equivalent multi-start solutions
span approximately 0.53, 0.32, 0.63 and 0.72 mm in center Z, respectively.
Consequently, this model does not produce a reliable slope with both widths
free; the combined map labels its displayed centers as unconstrained and
omits their line.
The final live checks confirmed both axes homed and stationary, the jack
fault-free at Z = 2.000 mm, Y = 43.967 mm, and `TRIG_ENABLE = 0`.
All 95 relevant regression tests passed.

## All column-15 rows from measured centers (2026-10-28)

`--rows-json` replaces the nominal four-row grid with every fitted center from a
`python -m laser_daq rows` scan, each snapped to the shared 0.1 mm Y lattice so the
combined max map still bins all pixels together. `--z-center C` (with
`--z-half-width`, default 1 mm) sets Z = C ± 1 mm. Each pixel is a 21×21 snake.

```bash
python -m laser_daq yz \
  --baseline-yaml ../../module_test_sw/results/667/2026-09-14-15-25-57/module_667_etroc_1_baseline_auto.yaml \
  --rows-json laser_self_trigger/rows_c15_tune96p4_20261028_v2/rows.json \
  --z-center 9.925012 --tune 96.4 --duration 1 --decode-mode merge-low-high \
  --output-dir laser_self_trigger/yz_c15_all_tune96p4_20261028
```

Only Y (stage channel 1) and the lab jack move. `run_yz` refuses any other
`--stage-channel`; X (channel 2) is only read, and its readback is recorded at
the start and end (`x_readback_mm`, `x_unchanged`). The X stage sits close to
the hybrid module: never command it from these scans.

Diagnostics recorded so a negative tilt result can be followed up without
repeating the acquisition:

- **Acquisition order** alternates ends (`--order alternate`: r0, r15, r1, r14, …)
  so row and acquisition time are not correlated.
- **Reference point**: the first row's fitted center at the Z center is
  re-measured before each pixel, every `--reference-every` points (default 147)
  and at the end (`references`, under `references/ref_NNNN/`), with readout-board
  temperatures (`rb.read_temp()` and the DAQ lpGBT; ETROC registers are never
  written).
- **Per point** (in `yz_scan.json` samples): acquisition time, laser head
  temperature, measured trigger rate and TUNE readback (from the `mState?` read
  already made every point), all hits and the odd CAL ≥ 300 population, TOT
  median/σ/10th/90th percentile, TOA and CAL mean/σ, TOT-vs-TOA slope, rate,
  lost words and bad-chunk count. Each point directory also holds
  `diagnostics.json` (TOT and TOA histograms, mean TOT in eight TOA bins) beside
  the full `events.root`.
- `yz_diagnostics.json/.png`: per-pixel paraboloid within ±0.5 mm of the maximum
  bin (apex Y/Z, peak TOT), the apex-Z-vs-Y line (tilt test), peak TOT vs row,
  and reference TOT vs hours with laser temperature.

The angle fits and plots now accept any number of pixels (Student-t quantile
for n − 2 degrees of freedom; panels in row order). In-run plot failures are
recorded in `plot_errors` instead of stopping the scan, and `yz_scan.json` is
checkpointed at most every 10 s and at each pixel end; `--resume` re-acquires
anything not yet checkpointed. Measured pace: 2.4 s per point, about 5 h for
16 pixels.

### Result: all 16 rows, TUNE 96.4, Z = 9.925 ± 1 mm (2026-10-28)

`laser_self_trigger/yz_c15_all_tune96p4_20261028/`: 7,056 points and 49
references in 4.86 h, complete, zero lost FIFO words, no plot errors. X read
0.000 mm at start and end (`x_unchanged`).

**Tilt in Y–Z is real but small.** Each pixel's best Z falls linearly with Y:
dZ/dY = −0.0086 ± 0.0002 (−0.49°) from local apexes (16 pixels, 4 µm residual
RMS); −0.0087 (−0.50° ± 0.01°) from full paraboloids, −0.0086 from the
Gaussian⊗pixel centers and −0.0089 from sampled maxima. Best Z goes from 9.906
(r0c15) to 9.744 mm (r15c15), 0.17 mm across the column. At the fixed Z = 9.925
of the row scan this costs 3 TOT (r0–r2) rising to 7–8 TOT (r13–r15).

**The tilt does not explain the TOT pattern.** At each pixel's own best bin,
mean TOT is 103.0, 96.0, 97.8, 89.4, 90.3, 85.7, 83.4, 82.8, 84.9, 92.2, 88.8,
91.6, 87.5, 90.1, 88.1, 90.9 for r0–r15: highest at r0, lowest at r6–r8, partly
recovering for r9–r15 (not monotonic; linear row slope −0.48 ± 0.29, 5 TOT RMS
about it). Excluded by the recorded diagnostics:

- Drift: the r0c15 reference stayed at 103.8 ± 0.7 TOT for 4.9 h (+0.22 TOT/h);
  laser head 22.25–22.37 °C, trigger 40,009 Hz, TUNE readback 96.40 throughout.
  The apparent correlation with acquisition time (−0.70) comes from rows 0→7
  being acquired in time order on one side of the alternating sequence.
- Illumination: every peak bin had 15.0–17.0k accepted hits at 15.0–15.8 kHz
  (full overlap everywhere).
- Beam size: Gaussian⊗pixel σ_Y 0.25–0.27 mm and σ_Z 0.19–0.23 mm for r1–r15
  (r0: 0.31/0.23), with no dip where TOT is low. Fitted "pixel widths" track TOT
  (r = 0.89) because a stronger response widens the half-max region.
- TDC calibration: CAL 169.5–173.7 (corr −0.24 with TOT); rescaling TOT by CAL
  leaves the pattern unchanged.
- Threshold setting: applied DAC (baseline + 20) corr +0.14 with TOT.
- TOA phase: mean TOA 354–362 and TOT-vs-TOA slopes ≤ 0.005 TOT per TOA code.

The remaining 83–103 spread is therefore in the pixels' response (front-end
gain/discriminator or LGAD gain). A fixed-charge injection (QInj) TOT
measurement per pixel would separate front-end electronics (same pattern under
QInj) from the sensor or optical coupling (QInj flat). TUNE 96.4 gives TOT ≈ 100
only for r0c15.

