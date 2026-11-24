"""Offline pixel-location tests; no test opens a hardware connection."""

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from laser_daq.cli import main
from laser_daq.config import Settings
from laser_daq.locate import half_max_center, raster, run_locate, stepped_axis
from laser_daq.session import HardwareSession

BASELINE = str(Path(__file__).resolve().parents[1] /
    "results/667/2026-09-14-15-25-57/module_667_etroc_1_baseline_auto.yaml")


class FakeSession:
    """Laser lights r5c15 for 1.0 <= Y <= 2.0 and Z <= 0.5 unless `box` says otherwise."""

    def __init__(self, fail_at=None, box=(1., 2., float("-inf"), .5)):
        self.box = box
        self.position = None
        self.selected = ()
        self.selections = 0
        self.probes = []
        self.disabled = False
        self.fail_at = fail_at

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def prepare(self, point, directory):
        if self.fail_at is not None and len(self.probes) >= self.fail_at:
            raise RuntimeError("stage fault")
        self.position = (point.position_mm, point.z_mm)
        return {"position_mm": point.position_mm, "z_mm": point.z_mm}

    def select_qc_pixels(self, rows):
        self.selected = tuple(rows)
        self.selections += 1

    def count_triggers(self, seconds):
        y, z = self.position
        y0, y1, z0, z1 = self.box
        lit = 5 in self.selected and y0 <= y <= y1 and z0 <= z <= z1
        self.probes.append((self.position, self.selected))
        return (4000 if lit else 0), seconds

    def disable_qc_pixels(self):
        self.disabled = True


class LocateTests(unittest.TestCase):
    def settings(self, **kwargs):
        return Settings(baseline_yaml=BASELINE, row=0, col=15, **kwargs)

    def test_axes_cover_far_edge_and_raster_snakes(self):
        self.assertEqual(stepped_axis(0, 1.3, .65), [0, .65, 1.3])
        self.assertEqual(stepped_axis(0, 1, .65), [0, .65, 1.])
        y, z, positions = raster(0, 1, 0, 1, .5)
        self.assertEqual(positions[:6], [(0, 0), (.5, 0), (1, 0), (1, .5), (.5, .5), (0, .5)])
        self.assertEqual(len(positions), len(y) * len(z))
        for bad in ((0, 1, 0), (1, 0, .5), (0, float("nan"), .5)):
            with self.assertRaises(ValueError):
                stepped_axis(*bad)

    def test_one_pixel_at_a_time_finds_lit_pixel(self):
        with tempfile.TemporaryDirectory() as temp:
            session = FakeSession()
            report = run_locate(self.settings(), Path(temp) / "scan", y_min=0, y_max=3, z_start=0,
                                z_stop=1, step=.5, stop_when_found=False,
                                session_factory=lambda _: session, plotter=Mock())
            saved = json.loads((Path(temp) / "scan/locate.json").read_text())
        self.assertTrue(saved["complete"])
        self.assertNotIn("center", saved)
        self.assertTrue(session.disabled)
        self.assertTrue(all(len(selected) == 1 for _, selected in session.probes))
        self.assertEqual(len(session.probes), 7 * 3 * 16)
        # Row order alternates, so each position after the first reuses one selection.
        self.assertEqual(session.selections, 7 * 3 * 16 - (7 * 3 - 1))
        summary = report["summary"]
        self.assertEqual(summary["best_pixel"], "r5c15")
        self.assertEqual(list(summary["pixels"]), ["r5c15"])
        pixel = summary["pixels"]["r5c15"]
        self.assertEqual(pixel["lit_positions"], 6)  # Y 1.0/1.5/2.0 at Z 0/0.5
        self.assertAlmostEqual(pixel["centroid_y_mm"], 1.5)
        self.assertAlmostEqual(pixel["centroid_z_mm"], .25)

    def test_prefilter_tests_rows_singly_only_where_signal_seen(self):
        with tempfile.TemporaryDirectory() as temp:
            session = FakeSession()
            report = run_locate(self.settings(), Path(temp) / "scan", y_min=0, y_max=3, z_start=0,
                                z_stop=1, step=.5, prefilter=True, stop_when_found=False,
                                session_factory=lambda _: session, plotter=Mock())
        all_rows = [probe for probe in session.probes if len(probe[1]) == 16]
        single = [probe for probe in session.probes if len(probe[1]) == 1]
        self.assertEqual(len(all_rows), 21)
        self.assertEqual(len(single), 6 * 16)
        # All-row selection is rewritten only after the six lit positions.
        self.assertEqual(session.selections, 1 + 6 + 6 * 16)
        self.assertEqual(report["summary"]["best_pixel"], "r5c15")

    def test_half_max_center_interpolates_edges_and_flags_unbracketed(self):
        samples = [{"coord_mm": c, "rate_hz": r} for c, r in
                   ((0., 0.), (.1, 1000.), (.2, 4000.), (.3, 4000.), (.4, 3000.), (.5, 0.))]
        fit = half_max_center(samples)
        self.assertAlmostEqual(fit["low_edge_mm"], .1 + (1000 - 2000) / (1000 - 4000) * .1)
        self.assertAlmostEqual(fit["high_edge_mm"], .4 + (3000 - 2000) / 3000 * .1)
        self.assertTrue(fit["bracketed"])
        self.assertEqual(fit["peak_mm"], .2)
        fit = half_max_center(samples[2:])
        self.assertFalse(fit["bracketed"])
        self.assertEqual(fit["low_edge_mm"], .2)

    def test_first_lit_pixel_is_centered_then_scan_exits(self):
        with tempfile.TemporaryDirectory() as temp:
            session = FakeSession()
            report = run_locate(self.settings(), Path(temp) / "scan", y_min=0, y_max=3, z_start=0,
                                z_stop=1, step=.5, prefilter=True,
                                session_factory=lambda _: session, plotter=Mock())
            saved = json.loads((Path(temp) / "scan/locate.json").read_text())
        self.assertTrue(saved["complete"] and saved["stopped_early"])
        self.assertEqual(len(saved["points"]), 3)  # first lit raster point is Y=1, Z=0
        center = report["center"]
        self.assertEqual(center["pixel"], "r5c15")
        self.assertAlmostEqual(center["center_y_mm"], 1.5)  # edges 0.95 and 2.05
        self.assertTrue(center["y_scan"]["bracketed"])
        self.assertAlmostEqual(center["center_z_mm"], .275)  # Z sweep clipped at the 0 limit
        self.assertFalse(center["z_scan"]["bracketed"])
        self.assertTrue(center["confirmed"])
        self.assertEqual(session.position, (1.5, .275))  # left on the center
        centering = [p for p in session.probes if p[1] == (5,)]
        self.assertTrue(all(0 <= y <= 3 and 0 <= z <= 1 for (y, z), _ in centering))
        self.assertTrue(session.disabled)

    def test_failure_keeps_partial_report_and_disables_pixels(self):
        with tempfile.TemporaryDirectory() as temp:
            session = FakeSession(fail_at=40)
            with self.assertRaisesRegex(RuntimeError, "stage fault"):
                run_locate(self.settings(), Path(temp) / "scan", y_min=0, y_max=3, z_start=0,
                           z_stop=1, step=.5, stop_when_found=False,
                           session_factory=lambda _: session, plotter=Mock())
            saved = json.loads((Path(temp) / "scan/locate.json").read_text())
        self.assertFalse(saved["complete"])
        self.assertIn("stage fault", saved["error"])
        self.assertEqual(len(saved["points"]), 3)
        self.assertTrue(session.disabled)

    def test_center_at_extends_sweeps_until_both_edges_found(self):
        # As on hardware: first hit near the pixel's low corner, wider than +/- 1.3 mm.
        with tempfile.TemporaryDirectory() as temp:
            session = FakeSession(box=(37.4, 39.3, 8.85, 10.45))
            report = run_locate(self.settings(), Path(temp) / "scan", y_min=0, y_max=59.8,
                                z_start=0, z_stop=12, center_at=(37.7, 9.1), plotter=Mock(),
                                session_factory=lambda _: session)
        center = report["center"]
        self.assertEqual(len(report["points"]), 1)  # no raster
        for axis, value, edges in (("y_scan", 38.35, (37.35, 39.35)), ("z_scan", 9.65, (8.85, 10.45))):
            scan = center[axis]
            self.assertTrue(scan["bracketed"])
            self.assertEqual(scan["extensions"], 1)
            self.assertAlmostEqual(scan["low_edge_mm"], edges[0])
            self.assertAlmostEqual(scan["high_edge_mm"], edges[1])
            self.assertEqual(len({s["coord_mm"] for s in scan["samples"]}), len(scan["samples"]))
        self.assertAlmostEqual(center["center_y_mm"], 38.35)
        self.assertAlmostEqual(center["center_z_mm"], 9.65)
        self.assertTrue(center["bracketed"] and center["confirmed"])
        self.assertEqual(session.position, (center["center_y_mm"], center["center_z_mm"]))

    def test_center_at_report_plots_without_raster_grid(self):
        with tempfile.TemporaryDirectory() as temp:
            run_locate(self.settings(), Path(temp) / "scan", y_min=0, y_max=59.8, z_start=0,
                       z_stop=12, center_at=(37.7, 9.1),
                       session_factory=lambda _: FakeSession(box=(37.4, 39.3, 8.85, 10.45)))
            self.assertTrue((Path(temp) / "scan/locate.png").exists())
            self.assertTrue((Path(temp) / "scan/locate_center.png").exists())

    def test_extension_stops_at_limits_and_after_two_pitches(self):
        with tempfile.TemporaryDirectory() as temp:
            session = FakeSession(box=(0., 59.8, 0., 12.))  # lit everywhere: never bracketed
            report = run_locate(self.settings(), Path(temp) / "scan", y_min=10, y_max=20,
                                z_start=0, z_stop=12, center_at=(15, 6), plotter=Mock(),
                                session_factory=lambda _: session)
        y_scan = report["center"]["y_scan"]
        self.assertEqual(y_scan["extensions"], 2)
        self.assertEqual((y_scan["samples"][0]["coord_mm"], y_scan["samples"][-1]["coord_mm"]), (11.1, 18.9))
        self.assertFalse(report["center"]["bracketed"])
        with tempfile.TemporaryDirectory() as temp:
            for bad in ((25, 6), (15, 13)):
                with self.assertRaisesRegex(ValueError, "center-at"):
                    run_locate(self.settings(), Path(temp) / "x", y_min=10, y_max=20, z_start=0,
                               z_stop=12, center_at=bad, session_factory=Mock(), plotter=Mock())
            with self.assertRaisesRegex(ValueError, "No lit"):
                run_locate(self.settings(), Path(temp) / "dark", y_min=10, y_max=20, z_start=0,
                           z_stop=12, center_at=(15, 6), plotter=Mock(),
                           session_factory=lambda _: FakeSession(box=(0, 0, 0, 0)))

    def test_resume_continues_without_repeating_positions(self):
        options = dict(y_min=0, y_max=3, z_start=0, z_stop=1, step=.5, stop_when_found=False,
                       plotter=Mock())
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp) / "scan"
            with self.assertRaises(RuntimeError):
                run_locate(self.settings(), directory, session_factory=lambda _: FakeSession(fail_at=40),
                           **options)
            for changed in (dict(step=.25), dict(prefilter=True), dict(tune=89.)):
                with self.assertRaisesRegex(ValueError, "changed"):
                    run_locate(self.settings(), directory, resume=True, session_factory=Mock(),
                               **(options | changed))
            session = FakeSession()
            report = run_locate(self.settings(), directory, resume=True,
                                session_factory=lambda _: session, **options)
            self.assertTrue(report["complete"])
            self.assertEqual(report["resumes"], 1)
            self.assertNotIn("error", report)
            measured = [(p["y_mm"], p["z_mm"]) for p in report["points"]]
            self.assertEqual(len(measured), 21)
            self.assertEqual(len(set(measured)), 21)
            self.assertEqual(len(session.probes), (21 - 3) * 16)  # only the 18 missing positions
            self.assertEqual(report["summary"]["best_pixel"], "r5c15")
            with self.assertRaisesRegex(ValueError, "already finished"):
                run_locate(self.settings(), directory, resume=True, session_factory=Mock(), **options)
            with self.assertRaises(FileExistsError):
                run_locate(self.settings(), directory, session_factory=Mock(), **options)

    def test_resume_can_extend_z_but_not_drop_measured_positions(self):
        options = dict(y_min=0, y_max=3, z_start=0, step=.5, stop_when_found=False, plotter=Mock())
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp) / "scan"
            with self.assertRaises(RuntimeError):
                run_locate(self.settings(), directory, z_stop=1, session_factory=lambda _: FakeSession(fail_at=40),
                           **options)
            with self.assertRaisesRegex(ValueError, "not in the new grid"):
                run_locate(self.settings(), directory, z_stop=1, resume=True, session_factory=Mock(),
                           **(options | {"y_min": .5}))
            session = FakeSession()
            report = run_locate(self.settings(), directory, z_stop=2, resume=True,
                                session_factory=lambda _: session, **options)
        self.assertEqual(report["z_mm"], [0, .5, 1, 1.5, 2])
        self.assertEqual(report["grid_changes"][0]["from"]["z_mm"], [0, .5, 1])
        self.assertEqual(len(report["points"]), 7 * 5)
        self.assertEqual(len(session.probes), (35 - 3) * 16)
        # Row parity is unchanged, so the snake continues in the same direction.
        self.assertEqual([p["y_mm"] for p in report["points"][7:14]], [3, 2.5, 2, 1.5, 1, .5, 0])

    def test_invalid_requests_fail_before_hardware(self):
        factory = Mock()
        cases = [dict(settings=self.settings().__class__(baseline_yaml=BASELINE, row=0, col=14)),
                 dict(rows=(16,)), dict(rows=(3, 3)), dict(y_max=100.), dict(z_stop=51.),
                 dict(probe_seconds=0.), dict(min_counts=0), dict(center_step=0.), dict(center_step=1.)]
        for case in cases:
            settings = case.pop("settings", self.settings())
            options = dict(y_min=0, y_max=3, z_start=0, z_stop=1, step=.5) | case
            with tempfile.TemporaryDirectory() as temp:
                with self.assertRaises(Exception):
                    run_locate(settings, Path(temp) / "scan", session_factory=factory, **options)
                self.assertFalse((Path(temp) / "scan").exists())
        factory.assert_not_called()

    def test_count_triggers_discards_fifo_and_handles_rollover(self):
        session = HardwareSession(self.settings())
        session.kcu, session.rb, session.fifo = Mock(), Mock(), Mock()
        session.ensure_ready, session.start = Mock(), Mock()
        session.event_count = Mock(side_effect=[2**32 - 10, 90])
        with patch("laser_daq.session.reference.read_node", return_value=0), \
                patch("laser_daq.session.pilas.require_emission") as emission, \
                patch("laser_daq.session.time.sleep"):
            count, seconds = session.count_triggers(.2)
        emission.assert_called_once()
        self.assertEqual(count, 100)
        self.assertGreaterEqual(seconds, 0)
        session.start.assert_called_once()
        self.assertEqual(session.fifo.reset.call_count, 2)
        session.rb.self_trig_stop.assert_called()

    def test_selection_allows_columns_13_to_15_only(self):
        session = HardwareSession(self.settings())
        session.kcu, session.rb, session.etroc = Mock(), Mock(), Mock()
        session.etroc.rd_reg.side_effect = lambda name, row, col: {"QInjEn": 0, "disTrigPath": 0,
                                                                   "disDataReadout": 0}.get(name, None)
        with patch("laser_daq.session.reference.read_node", return_value=0), \
                patch("laser_daq.session.reference.configure_laser_pixel"), \
                patch("laser_daq.session.reference.set_l1a_delay"):
            for bad, col in (([16], 15), ([-1], 15), ([], 15), ([0], 12)):
                with self.assertRaisesRegex(ValueError, "columns 13..15"):
                    session.select_qc_pixels(bad, col)
            session.etroc.rd_reg.side_effect = None
            session.etroc.rd_reg.return_value = 0
            with patch("laser_daq.session.reference.pixel_dac_value", return_value=0):
                session.select_qc_pixels([15])
                self.assertEqual((session.settings.row, session.settings.col), (15, 15))
                session.select_qc_pixels([3], 14)  # read through the column-15 spot (MIP scans)
        self.assertEqual((session.settings.row, session.settings.col), (3, 14))
        self.assertEqual((session.args.row, session.args.col), (3, 14))

    def test_cli_dry_run_reports_plan_without_hardware(self):
        out = io.StringIO()
        with tempfile.TemporaryDirectory() as temp, contextlib.redirect_stdout(out), \
                patch("laser_daq.locate.run_locate") as run:
            self.assertEqual(main("locate", ["--baseline-yaml", BASELINE, "--y-min", "0", "--y-max", "2.6",
                                             "--z-stop", "1.3", "--output-dir", f"{temp}/scan",
                                             "--dry-run"]), 0)
        run.assert_not_called()
        plan = json.loads(out.getvalue())["locate"]
        self.assertEqual(plan["y_mm"], [0, .65, 1.3, 1.95, 2.6])
        self.assertEqual(plan["z_mm"], [0, .65, 1.3])
        self.assertEqual(plan["positions"], 15)
        self.assertEqual(plan["probes_per_position"], 16)


if __name__ == "__main__":
    unittest.main()
