# Four-pixel QC with the existing laser DAQ

Use `python -m laser_daq qc`. The same entry point also accepts `acquire`,
`position`, and `tune`; the existing scripts continue to work.

QC reuses `HardwareSession`, `run_scan`, acquisition, ROOT output, and center
analysis. It adds only adaptive row selection and quadratic centering. There
is no separate production simulator: fake inputs exercise this same workflow
in `tests/test_laser_qc.py`.

From the repository root, use the hardware environment from `setup.sh`:

```bash
.venv/bin/python -m laser_daq qc \
  --baseline-yaml results/667/2026-09-14-15-25-57/module_667_etroc_1_baseline_auto.yaml \
  --stage-port /dev/ttyUSB0 --pilas-port /dev/ttyUSB2 \
  --decode-mode merge-low-high --tune 90 \
  --y-min "$QC_CLEAR_Y_MIN_MM" --y-max "$QC_CLEAR_Y_MAX_MM" \
  --scan-duration 1 --max-events 20000 \
  --output-dir laser_self_trigger/qc_review --dry-run
```

Set the two `QC_CLEAR_Y_*` variables to a physically checked interval clear
of cabling. No real clearance interval is assumed from the fake fixture or
the controller's 0–60 mm travel envelope. Dry-run validates configuration and
prints the adaptive plan without opening devices. Remove `--dry-run` to run.
The output directory must be new. Port names above came from the September
29 inspection; verify identities if connections change.

The fixed sequence is r3c15 -> r2c15 -> r1c15 -> r0c15. Discovery measures
each allowed pixel separately at the current homed/stationary Y, with all
other 255 DACs at 1023. Among pixels with >=100 accepted hits and a finite,
positive mean TOT, choose the highest mean TOT. If multiple pixels qualify,
the winner must exceed the runner-up by more than 10%; close responses stop
as ambiguous. This is an operational separation margin, not a statistical
confidence estimate. Missing signal also stops. The winner must be r3c15
for this four-row decreasing-Y run; selecting a lower row stops without
searching or homing. The quadratic scan then confirms the chosen center.

For each row, select only that pixel using baseline + DAC offset, then scan
21 inclusive points from anchor +1 mm to anchor -1 mm in 0.1 mm increments.
Fit mean TOT against actual Y readbacks, using >=100 accepted hits per point
and points within 0.5 mm of the observed maximum. The mean includes both
pulses with CAL (160,200) and TOT (0,300) cuts; it is not a timing fit or a
separate TOT1 fit. Require five distinct samples, negative curvature,
R-squared >=0.9, and a bracketed interior maximum.

Move to that maximum and take one acquisition using the normal event target
(default 20,000) or `--duration`, followed by the existing analysis unless
`--no-analysis` is set. The next row's anchor is this center minus 1.3 mm.
Verify signal at that estimate, then scan and refit its center. Discovery,
verification, and scan acquisitions use `--scan-duration` (default 1 s), so
weak/no-signal scan points finish without waiting for an event target.

Each complete local scan is checked against the specified interval before
approaching the next row. Row-to-row moves decrease Y; the local +/-1 mm
sweeps and centering moves include positive Y motion. Failed discovery,
signal, acquisition, fit, or bounds checks stop the workflow. Final cleanup
stops triggers and sets all DACs to 1023; it leaves Y and TUNE at their last
values and performs no return/home move. This is a software command boundary,
not a physical cable interlock.

`qc.json` records settings, each pixel's discovery hits and mean TOT, the
selected pixel and separation margin, each scan, fit diagnostics,
and center measurements. Subdirectories contain normal `run_scan` manifests,
ROOT files, summaries, and center analysis. Pixel positions and homing history
are not published or changed. `complete` means the acquisitions and workflow
completed, not that measured timing performance passed a QC specification.

Offline checks:

```bash
.venv/bin/python -m unittest discover -s tests -p test_laser_qc.py -v
.venv/bin/python -m unittest discover -s tests -p test_laser_daq.py -v
```

The fake fixture predicts centers 48.28, 46.95, 45.68, and 44.35 mm from an
invented starting position of 48.20 mm. These are regression inputs, not
hardware calibration or clearance limits.

## Stationary live check, September 29, 2026

Y was verified homed/stationary at 47.000 mm. All stage `move_to` calls were
explicitly blocked during the diagnostic. TUNE was already 90% manual and
needed no write. Module 667 / ETROC 1 used the September 14 baseline plus
20 DAC and explicit `merge-low-high` decoding. Each capture requested 1 s.

| Enabled pixels | Actual trigger interval (s) | r3c15 hits | r2c15 hits | Lost FIFO words | Flagged chunks |
| --- | ---: | ---: | ---: | ---: | ---: |
| r3,r2,r1,r0c15, repeat | 1.367 | 21,471 | 21,306 | 20,144 | 7 |
| r3c15 alone | 1.038 | 19,985 | 0 | 0 | 1 |
| r2c15 alone | 1.030 | 0 | 19,309 | 0 | 0 |

Both single-pixel captures completed the acquisition contract; the flagged
r3 chunk was retained under the existing DAQ policy. Accepted mean TOT was
129.08 for r3 and 59.19 for r2 at the same Y. This establishes a two-pixel
response, without identifying its physical cause. The simultaneous capture
failed completeness due to FIFO loss and would stop QC before fitting.

ROOT array dependencies and the schema now initialize before enabling
triggers. That change did not resolve simultaneous discovery overflow; no
claim of loss-free multi-pixel operation is made. These observations motivated
the separate-pixel mean-TOT discovery above; simultaneous discovery is no
longer used. No four-row scan was attempted during that stationary check.

Captures are under `laser_self_trigger/qc_stationary_20260929*`. The stage
was left at 47.000 mm, triggers stopped, and all pixel DACs set to 1023.
Offline validation passed 8 QC, 23 DAQ, and 2 motion-safety tests.

Subsequent separate 46–48 mm scans confirmed r3c15's center at approximately
46.867 mm. At 47.0 mm their mean TOT values were 129.20 (r3) and 58.37 (r2),
so the new discovery rule selects r3 even though both pixels have substantial
hit counts. Artifacts: `laser_self_trigger/two_pixel_y_scan_47mm_20260929/`.
