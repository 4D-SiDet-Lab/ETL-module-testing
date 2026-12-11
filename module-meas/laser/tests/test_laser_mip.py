"""Offline MIP-TUNE/resolution scan tests; no hardware."""

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from laser_daq.cli import main
from laser_daq.config import Settings
from laser_daq.mip import find_mip_tune, pitch_positions, rows_positions, run_mip, tilt_positions

ROOT = Path(__file__).resolve().parents[1]
BASELINE = str(ROOT / "results/667/2026-09-14-15-25-57/module_667_etroc_1_baseline_auto.yaml")
TILT = ROOT / "tests/fixtures/yz_c15_tilt.json"  # apex line and peak fits of the 2026-10-28 yz scan
ROWS = ROOT / "tests/fixtures/rows_c15_fit.json"  # fitted Y centers of the 2026-10-28 rows scan (Z 9.925)


def true_mip(row, col):
    """Invented response: column 14 needs 15% more light, column 13 never reaches TOT 100."""
    return {15: 96.4 - .3 * row, 14: 81.4 - .3 * row}.get(col)


def response(row, col, tune):
    if col == 13:
        return None if tune > 50 else 40 - .5 * tune
    return max(0., min(130., 100 + 17 * (true_mip(row, col) - tune)))


class FakeSession:
    def __init__(self):
        self.pixel = self.tune = None
        self.selections, self.points = [], []
        self.disabled = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def require_axes_homed(self):
        pass

    def x_readback(self):
        return 0.

    def select_qc_pixels(self, rows, col=15):
        self.pixel = (rows[0], col)
        self.selections.append(self.pixel)

    def prepare(self, point, directory):
        self.tune = point.tune
        self.points.append((point.position_mm, point.z_mm))
        return {"position_mm": point.position_mm, "z_mm": point.z_mm}

    def count_triggers(self, seconds):
        return (0 if response(*self.pixel, self.tune) is None else 3000), seconds

    def disable_qc_pixels(self):
        self.disabled = True


def fake_scan(settings, points, directory, analysis, session_factory, check_external):
    assert not analysis
    point = points[0]
    return {"points": [{"position_mm": point.position_mm, "directory": f"{settings.row}|{settings.col}|{point.tune}",
                        "state": {"position_mm": point.position_mm, "z_mm": point.z_mm,
                                  "mode": settings.max_events or settings.duration}}]}


def fake_stats(directory, row, col):
    r, c, tune = directory.split("|")
    return {"hits": 30000, "mean_tot": response(int(r), int(c), float(tune)), "mean_tot_err": .2}


class MipTests(unittest.TestCase):
    def test_search_brackets_then_fits_the_crossing(self):
        measured = []

        def measure(tune):
            measured.append(tune)
            return {"hits": 30000, "mean_tot": response(2, 15, tune)}

        result = find_mip_tune(measure, 92.)
        self.assertEqual(result["status"], "bracketed")
        self.assertEqual(result["bracket"], [94., 96.])
        self.assertEqual(result["mip_tune"], 95.8)
        self.assertAlmostEqual(result["fit"]["slope_tot_per_percent"], -17)
        self.assertEqual(len(measured), len(set(measured)))  # no TUNE is measured twice

    def test_unreachable_pixel_checks_full_intensity_early(self):
        result = find_mip_tune(lambda t: {"hits": 30000, "mean_tot": response(0, 13, t)}, 80.)
        self.assertEqual(result["status"], "unreachable")
        stages = [s["stage"] for s in result["samples"]]
        self.assertEqual(stages[:5], ["start", "coarse", "coarse", "coarse", "floor"])
        self.assertIn("diagnostic", stages)

    def test_scan_holds_each_column15_spot_and_finds_every_column(self):
        positions, tilt = tilt_positions(TILT, [0, 1, 2])
        session = FakeSession()
        analyzed = []
        with tempfile.TemporaryDirectory() as temp:
            report = run_mip(Settings(baseline_yaml=BASELINE, row=0, col=15), Path(temp) / "mip",
                             positions=positions, tilt=tilt, rows=[0, 1, 2], y_min=0, y_max=59.8,
                             session_factory=lambda _: session, scan_runner=fake_scan, stats_reader=fake_stats,
                             analyzer=lambda d, r, c: analyzed.append((r, c)),
                             resolution_reader=lambda d: {"pixel_resolution_ps": 35., "pixel_resolution_err_ps": .3})
            out = Path(temp) / "mip"
            saved = json.loads((out / "mip_resolution.json").read_text())
            for name in ("resolution_map.png", "tot_map.png", "tune_map.png", "tune_scans_c14.png",
                         "mip_summary.png", "mip_resolution.csv", "tune_scans/tune_scan_r1c13.png"):
                self.assertTrue((out / name).is_file(), name)
        self.assertTrue(saved["complete"] and saved["x_unchanged"] and session.disabled)
        # Only the three row spots are ever visited: columns 14/13 never move the laser.
        self.assertEqual(set(session.points), {(positions[r]["y_mm"], positions[r]["z_mm"]) for r in range(3)})
        self.assertEqual(sorted(set(session.selections)), [(r, c) for r in range(3) for c in (13, 14, 15)])
        by_pixel = {p["pixel"]: p for p in report["pixels"]}
        for row in range(3):
            for col in (15, 14):
                pixel = by_pixel[f"r{row}c{col}"]
                self.assertTrue(pixel["mip_matched"])
                self.assertLessEqual(abs(pixel["final"]["tune"] - true_mip(row, col)), .1)
                self.assertEqual(pixel["resolution"]["pixel_resolution_ps"], 35.)
            self.assertFalse(by_pixel[f"r{row}c13"]["mip_matched"])
            self.assertEqual(by_pixel[f"r{row}c13"]["final"]["tune"], 0.)
        self.assertEqual(sorted(analyzed), sorted((r, c) for r in range(3) for c in (13, 14, 15)))

    def test_rejects_x_channel_and_spots_outside_limits_before_hardware(self):
        positions, _ = tilt_positions(TILT, [0])
        factory = Mock()
        with tempfile.TemporaryDirectory() as temp:
            for settings, kwargs in ((Settings(baseline_yaml=BASELINE, row=0, col=15, stage_channel=2), {}),
                                     (Settings(baseline_yaml=BASELINE, row=0, col=15), {"y_max": 30}),
                                     (Settings(baseline_yaml=BASELINE, row=0, col=15), {"cols": [12]})):
                with self.assertRaises(ValueError):
                    run_mip(settings, Path(temp) / "mip", positions=positions, rows=[0],
                            session_factory=factory, **({"y_min": 0, "y_max": 59.8} | kwargs))
        factory.assert_not_called()

    def test_cli_dry_run_uses_the_tilt_line(self):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as temp, contextlib.redirect_stdout(out):
            self.assertEqual(main("mip", ["--baseline-yaml", BASELINE, "--tilt-json", str(TILT),
                                          "--y-min", "0", "--y-max", "59.8",
                                          "--output-dir", f"{temp}/mip", "--dry-run"]), 0)
        report = json.loads(out.getvalue())["mip"]
        self.assertEqual(report["cols"], [15, 14, 13])
        spots = report["spots"]
        slope = report["tilt"]["slope_dz_dy"]
        self.assertAlmostEqual((spots["r15c15"]["z_mm"] - spots["r0c15"]["z_mm"])
                               / (spots["r15c15"]["y_mm"] - spots["r0c15"]["y_mm"]), slope, places=5)


    def test_rows_json_spots_use_fitted_y_and_one_z(self):
        positions, source = rows_positions(ROWS, [0, 7, 15])
        self.assertEqual(source["kind"], "rows")
        self.assertAlmostEqual(positions[0]["y_mm"], 38.404341)
        self.assertAlmostEqual(positions[15]["y_mm"], 57.863783)
        self.assertEqual({p["z_mm"] for p in positions.values()}, {9.925012})
        positions, source = rows_positions(ROWS, [0, 1], z=9.5)
        self.assertEqual({p["z_mm"] for p in positions.values()}, {9.5})
        self.assertTrue(source["z_overridden"])
        self.assertEqual(source["rows_scan_z_mm"], 9.925012)

    def test_rows_json_rejects_rows_without_a_fit(self):
        report = json.loads(ROWS.read_text())
        del report["pixels"][3]["fit"]
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "rows.json"
            path.write_text(json.dumps(report))
            with self.assertRaisesRegex(ValueError, r"rows \[3\]"):
                rows_positions(path, [2, 3, 4])
            self.assertEqual(sorted(rows_positions(path, [2, 4])[0]), [2, 4])

    def test_scan_with_rows_json_visits_the_y_scan_spots(self):
        positions, source = rows_positions(ROWS, [0, 1])
        session = FakeSession()
        with tempfile.TemporaryDirectory() as temp:
            report = run_mip(Settings(baseline_yaml=BASELINE, row=0, col=15), Path(temp) / "mip",
                             positions=positions, spot_source=source, rows=[0, 1], cols=[15],
                             y_min=0, y_max=59.8, session_factory=lambda _: session, scan_runner=fake_scan,
                             stats_reader=fake_stats, analysis=False, plotter=lambda d: None)
        self.assertTrue(report["complete"])
        self.assertIsNone(report["tilt"])
        self.assertEqual(report["spot_source"]["kind"], "rows")
        self.assertEqual(set(session.points), {(positions[r]["y_mm"], 9.925012) for r in (0, 1)})

    def test_cli_dry_run_rows_json_has_no_tilt(self):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as temp, contextlib.redirect_stdout(out):
            self.assertEqual(main("mip", ["--baseline-yaml", BASELINE, "--rows-json", str(ROWS),
                                          "--z", "9.8", "--y-min", "0", "--y-max", "59.8",
                                          "--output-dir", f"{temp}/mip", "--dry-run"]), 0)
        report = json.loads(out.getvalue())["mip"]
        self.assertIsNone(report["tilt"])
        self.assertEqual(report["spot_source"]["kind"], "rows")
        self.assertEqual({s["z_mm"] for s in report["spots"].values()}, {9.8})
        self.assertAlmostEqual(report["spots"]["r1c15"]["y_mm"], 39.727743)

    def test_cli_requires_exactly_one_spot_source_and_matching_z_options(self):
        common = ["--baseline-yaml", BASELINE, "--y-min", "0", "--y-max", "59.8", "--dry-run"]
        for extra in ([], ["--rows-json", str(ROWS), "--tilt-json", str(TILT)],
                      ["--tilt-json", str(TILT), "--z", "9.8"],
                      ["--rows-json", str(ROWS), "--z-source", "apex"]):
            with tempfile.TemporaryDirectory() as temp, contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    main("mip", common + extra + ["--output-dir", f"{temp}/mip"])

    def test_pitch_spots_step_from_r0(self):
        positions, source = pitch_positions(38.4, 9.9, [0, 1, 15])
        self.assertEqual(source["kind"], "pitch")
        self.assertEqual({r: p["y_mm"] for r, p in positions.items()}, {0: 38.4, 1: 39.7, 15: 57.9})
        self.assertEqual({p["z_mm"] for p in positions.values()}, {9.9})
        # Steps count from row 0, not from the first row scanned; direction -1 walks to smaller Y.
        positions, _ = pitch_positions(40., 9.9, [4, 5], pitch=1.25, direction=-1)
        self.assertEqual({r: p["y_mm"] for r, p in positions.items()}, {4: 35., 5: 33.75})
        for kwargs in ({"z": None}, {"z": 9.9, "pitch": 0}, {"z": 9.9, "direction": 2}):
            with self.assertRaises(ValueError):
                pitch_positions(38.4, rows=[0], **kwargs)

    def test_cli_dry_run_r0_y_steps_and_checks_limits(self):
        common = ["--baseline-yaml", BASELINE, "--y-min", "0", "--y-max", "59.8", "--dry-run"]
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as temp, contextlib.redirect_stdout(out):
            self.assertEqual(main("mip", common + ["--r0-y", "38.4", "--z", "9.9",
                                                   "--output-dir", f"{temp}/mip"]), 0)
        report = json.loads(out.getvalue())["mip"]
        self.assertIsNone(report["tilt"])
        self.assertEqual(report["spot_source"]["kind"], "pitch")
        self.assertAlmostEqual(report["spots"]["r15c15"]["y_mm"], 57.9)
        # r15 would land at 59.9 mm, past --y-max 59.8; missing --z and stray options also fail.
        for extra in (["--r0-y", "40.4", "--z", "9.9"], ["--r0-y", "38.4"],
                      ["--r0-y", "38.4", "--z", "9.9", "--z-source", "apex"],
                      ["--rows-json", str(ROWS), "--pitch", "1.25"],
                      ["--r0-y", "38.4", "--z", "9.9", "--rows-json", str(ROWS)]):
            with tempfile.TemporaryDirectory() as temp, contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit, msg=extra):
                    main("mip", common + extra + ["--output-dir", f"{temp}/mip"])

if __name__ == "__main__":
    unittest.main()
