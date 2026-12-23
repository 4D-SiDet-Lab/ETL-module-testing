"""Offline column-15 row-scan tests; no hardware."""

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from laser_daq.cli import main
from laser_daq.config import Settings
from laser_daq.rows import run_row_scan

BASELINE = str(Path(__file__).resolve().parents[1] /
    "results/667/2026-09-14-15-25-57/module_667_etroc_1_baseline_auto.yaml")
PITCH = 1.29  # deliberately not the 1.3 mm guess


def true_center(row):
    return 38.33 + PITCH * row


class FakeSession:
    def __init__(self, dark_rows=()):
        self.dark_rows = set(dark_rows)
        self.row = None
        self.y = None
        self.disabled = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def select_qc_pixels(self, rows):
        self.row = rows[0]

    def prepare(self, point, directory):
        self.y = point.position_mm
        return {"position_mm": point.position_mm, "z_mm": point.z_mm}

    def count_triggers(self, seconds):
        offset = abs(self.y - true_center(self.row))
        if self.row in self.dark_rows or offset > 1.05:
            return 0, seconds
        return (3800 if offset <= .95 else 117), seconds  # slow at the pixel edge, as on hardware

    def disable_qc_pixels(self):
        self.disabled = True


SCANS = []


def fake_scan(settings, points, directory, analysis, session_factory):
    assert not analysis
    assert (settings.max_events, settings.duration) in ((20000, None), (None, 5.))
    SCANS.append((settings.max_events, [p.position_mm for p in points]))
    return {"points": [{"position_mm": p.position_mm, "state": {"position_mm": p.position_mm},
                        "directory": f"{p.position_mm}|{settings.row}", "quality_flagged": False}
                       for p in points]}


def fake_stats(directory, row):
    y = float(directory.split("|")[0])
    return {"hits": 20000, "mean_tot": 100 - 40 * (y - true_center(row)) ** 2}


class RowScanTests(unittest.TestCase):
    def settings(self):
        return Settings(baseline_yaml=BASELINE, row=0, col=15, timeout=20.)  # as the rows CLI sets

    def run_scan(self, temp, **kwargs):
        options = dict(rows=range(16), first_center=38.33, z=9.925, tune=96.4, y_min=0, y_max=59.8,
                       scan_runner=fake_scan, stats_reader=fake_stats, plotter=Mock()) | kwargs
        return run_row_scan(self.settings(), Path(temp) / "rows", **options)

    def test_quadratic_centers_follow_each_row_and_give_pitch(self):
        with tempfile.TemporaryDirectory() as temp:
            session = FakeSession()
            report = self.run_scan(temp, session_factory=lambda _: session)
            saved = json.loads((Path(temp) / "rows/rows.json").read_text())
        self.assertTrue(saved["complete"])
        self.assertTrue(session.disabled)
        for pixel in report["pixels"]:
            self.assertAlmostEqual(pixel["fit"]["center_y_mm"], true_center(pixel["row"]), places=6)
            self.assertEqual(len(pixel["samples"]), 21)
        self.assertAlmostEqual(report["pitch_fit"]["slope_mm_per_row"], PITCH, places=6)
        # Each window follows the previous fit, so the 1.3 mm guess never drifts.
        self.assertAlmostEqual(report["pixels"][15]["anchor_y_mm"], true_center(14) + 1.3, places=6)

    def test_slow_edge_points_use_timed_acquisition_not_event_target(self):
        SCANS.clear()
        with tempfile.TemporaryDirectory() as temp:
            report = self.run_scan(temp, rows=[0], session_factory=lambda _: FakeSession())
        (fast_target, fast), (slow_target, slow) = SCANS
        self.assertEqual((fast_target, slow_target), (20000, None))
        self.assertEqual(sorted(slow), [37.33, 39.33])  # the two window ends sit 1.0 mm out
        self.assertEqual(len(fast), 19)
        modes = {s["requested_y_mm"]: s["mode"] for s in report["pixels"][0]["samples"]}
        self.assertEqual(modes[37.33], "5 s")
        self.assertEqual(modes[38.33], "events")

    def test_dark_row_is_recorded_and_scan_continues_on_nominal_pitch(self):
        with tempfile.TemporaryDirectory() as temp:
            report = self.run_scan(temp, rows=range(4), session_factory=lambda _: FakeSession(dark_rows={1}))
        self.assertIn("Insufficient", report["pixels"][1]["error"])
        self.assertTrue(all(s["mean_tot"] is None for s in report["pixels"][1]["samples"]))
        self.assertAlmostEqual(report["pixels"][2]["anchor_y_mm"], true_center(0) + 2.6, places=6)
        self.assertIn("fit", report["pixels"][2])
        self.assertTrue(report["complete"])

    def test_windows_outside_limits_fail_before_hardware(self):
        factory = Mock()
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(ValueError, "outside"):
                self.run_scan(temp, y_max=50, session_factory=factory)
            for bad in (dict(rows=[16]), dict(rows=[0, 0]), dict(direction=2), dict(z=51)):
                with self.assertRaises(Exception):
                    self.run_scan(temp, session_factory=factory, **bad)
        factory.assert_not_called()

    def test_cli_dry_run_plans_rows_and_event_target(self):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as temp, contextlib.redirect_stdout(out):
            self.assertEqual(main("rows", ["--baseline-yaml", BASELINE, "--first-center", "38.33",
                                           "--z", "9.925", "--tune", "96.4", "--y-min", "0", "--y-max", "59.8",
                                           "--output-dir", f"{temp}/rows", "--dry-run"]), 0)
        report = json.loads(out.getvalue())
        self.assertEqual(report["settings"]["max_events"], 20000)
        self.assertEqual(report["settings"]["timeout"], 20.)
        self.assertEqual(report["rows"]["nominal_centers_mm"]["r15c15"], 57.83)


if __name__ == "__main__":
    unittest.main()
