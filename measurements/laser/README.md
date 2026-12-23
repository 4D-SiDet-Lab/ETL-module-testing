# Laser tests

Laser scans of an ETL module: find the lit pixel, scan position and laser intensity, and map the
time resolution pixel by pixel. They come from the `laser-daq-performance` branch of
[idutta/module_test_sw](https://gitlab.cern.ch/idutta/module_test_sw/-/tree/laser-daq-performance)
(commit `fb78445a`, by Irene Dutta and collaborators) and use the `tamalero` library of the
`module_test_sw` submodule.

> **Laser safety:** software never switches the laser on or off. A person turns it on at the
> controller (key switch, then the front-panel ON button). See
> [docs/pilas_tune.md](docs/pilas_tune.md#laser-emission-is-manual-only).

## Setup

Use the same Python environment as `module_test_sw` (Python 3.14), then add the extra packages:

```bash
cd measurements/laser
pip install -r ../../module_test_sw/requirements.txt -r requirements.txt
source setup.sh
```

Run `source setup.sh` in every new shell, and run every command from this folder.

## Before a laser scan

Power up the readout board and take a threshold scan with `module_test_sw`. Its results are the
baseline that the laser scans need:

```bash
cd ../../module_test_sw && source setup.sh
ipython test_tamalero.py -- --kcu <KCU address> --verbose --configuration modulev2 --power_up
ipython test_module.py -- --test_chip --hard_reset --configuration modulev2 --moduleid 667 --module 1 --etrocs 1
cd ../measurements/laser && source setup.sh
```

Pass that file to the scans as
`--baseline-yaml ../../module_test_sw/results/<module ID>/<time>/module_<module ID>_etroc_<n>_baseline_auto.yaml`.

## Running

```bash
python -m laser_daq {locate,rows,z,yz,mip,acquire,position,tune,qc} --help
```

Follow [laser_daq/README.md](laser_daq/README.md) for the full procedure, and use `--dry-run`
first: it prints the plan without touching hardware.

| File or folder | What it is |
|---|---|
| `laser_daq/` | The scans |
| `pilas_controller.py`, `dy_motion_v1.py`, `labjack_controller.py` | Laser intensity, X/Y stage and Z lab jack |
| `motion_safety.py`, `laser_homing.*`, `labjack_homing.*` | Travel limits and homing history. The `.json` files are the history of the FNAL stage and lab jack |
| `laser_self_trigger/` | Timing analysis and plots. Runs write their data in subfolders here |
| `dy_laser_self_trigger_standalone_v12.py` | Earlier script that `laser_daq` still builds on |
| `position_y_scan.py`, `tune_scan.py` | Earlier scans, for old results |
| `dy_test_module_L1Adelay_scan_fixed.py` | L1A delay scan with charge injection. Needs no laser |

## Tests

These open no hardware. The baseline they use is a real scan of module 667 from 2026-12-07.

```bash
python -m unittest discover -s tests
```

Four tests in `test_laser_mip.py` fail until `tests/fixtures/rows_c15_fit.json` is added. It was
never committed to the fork.

## Changes from the fork

- Paths point to the submodule: `setup.sh`, and the commands in the docs.
- The tests use a committed baseline file instead of one that was only on the test stand.
- Not copied: `dy_test_area/`, the v11 script, and the fork's edits to files that already exist in
  `module_test_sw`.
