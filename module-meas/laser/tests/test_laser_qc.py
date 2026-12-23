"""Exercise the actual QC orchestration with fake session/scan boundaries."""

from contextlib import AbstractContextManager
from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from laser_daq.config import Settings
from laser_daq.cli import parser_for, plan
from laser_daq.qc import discovery_pixel, fit_center, point_stats, run_qc
from laser_daq.root_writer import RootEventWriter
from laser_daq.session import HardwareSession
import dy_laser_self_trigger_standalone_v12 as reference

BASELINE = str(Path(__file__).resolve().parents[1] /
    "results/667/2026-09-14-15-25-57/module_667_etroc_1_baseline_auto.yaml")
FIXTURE = Path(__file__).parent / "fixtures" / "laser_qc_fake.json"


class FakeSession(AbstractContextManager):
    def __init__(self, settings, y=48.2):
        self.y, self.rows = y, ()
        self.selections, self.moves = [], []
        self.disabled = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def current_position(self):
        return self.y

    def select_qc_pixels(self, rows):
        self.rows = tuple(rows)
        self.selections.append(self.rows)

    def disable_qc_pixels(self):
        self.disabled = True


class QCTests(unittest.TestCase):
    def setUp(self):
        self.settings = Settings(baseline_yaml=BASELINE, row=3, col=15)
        self.fixture = json.loads(FIXTURE.read_text())
        self.session = FakeSession(self.settings)
        self.stats = {}
        self.calls = []

    def fake_scan(self, settings, points, directory, *, analysis, session_factory):
        self.assertIs(session_factory(settings).__enter__(), self.session)
        self.calls.append((directory.name, settings, points, analysis))
        directory.mkdir()
        manifest = {"points": []}
        for index, point in enumerate(points):
            self.session.moves.append((self.session.y, point.position_mm, directory.name))
            self.session.y = point.position_mm
            point_dir = directory / f"point_{index:04d}"
            point_dir.mkdir()
            hitmap = [[0]*16 for _ in range(16)]
            for row in self.session.rows:
                center = self.fixture["pixels"][f"r{row}c15"]["center_y_mm"]
                distance = point.position_mm - center
                hits = 1000 if abs(distance) <= .55 else 0
                hitmap[row][15] = hits
                if row == settings.row:
                    self.stats[str(point_dir)] = {"hits": hits,
                        "mean_tot": 180 - 90 * distance**2 if hits else None}
            (point_dir / "summary.json").write_text(json.dumps({"result": {"hitmap_16x16": hitmap}}))
            manifest["points"].append({"directory": str(point_dir), "state": {"position_mm": point.position_mm}})
        return manifest

    def run_fake(self, root, **kwargs):
        return run_qc(self.settings, root / "qc", tune=90, y_min=42, y_max=50,
                      session_factory=lambda _: self.session, scan_runner=self.fake_scan,
                      stats_reader=lambda directory, row: self.stats[str(directory)], **kwargs)

    def test_actual_workflow_finds_four_centers_reuses_session_and_center_policy(self):
        with tempfile.TemporaryDirectory() as temp:
            report = self.run_fake(Path(temp))
        self.assertTrue(report["complete"])
        self.assertEqual([p["pixel"] for p in report["pixels"]], list(self.fixture["pixels"]))
        for item in report["pixels"]:
            self.assertEqual(len(item["samples"]), 21)
            self.assertAlmostEqual(item["fit"]["center_y_mm"], self.fixture["pixels"][item["pixel"]]["center_y_mm"])
        centers = [call for call in self.calls if call[0].endswith("center")]
        self.assertEqual(len(centers), 4)
        for _, settings, points, analysis in centers:
            self.assertEqual(len(points), 1)
            self.assertEqual(settings.max_events, 20000)
            self.assertTrue(analysis)
        for name, settings, points, analysis in self.calls:
            if not name.endswith("center"):
                self.assertEqual(settings.duration, 1.0)
                self.assertIsNone(settings.max_events)
                self.assertFalse(analysis)
        self.assertEqual(self.session.selections, [(3,), (2,), (1,), (0,)] * 2)
        discovery_calls = [call for call in self.calls if call[0].endswith("discovery")]
        self.assertEqual(len(discovery_calls), 4)
        self.assertTrue(all(call[2][0].position_mm == 48.2 for call in discovery_calls))
        self.assertEqual(report["discovered_pixel"], "r3c15")
        probes = [m for m in self.session.moves if m[2].endswith("probe")]
        self.assertEqual(len(probes), 3)
        for previous, target, _ in probes:
            self.assertAlmostEqual(target - previous, -1.3)
        self.assertTrue(self.session.disabled)

    def test_wrong_no_or_ambiguous_discovery_stops_before_scan_motion(self):
        for y in (46.95, 49.0, 48.2):
            with self.subTest(y=y), tempfile.TemporaryDirectory() as temp:
                self.session = FakeSession(self.settings, y=y)
                if y == 48.2:
                    self.fixture["pixels"]["r2c15"]["center_y_mm"] = 48.1
                with self.assertRaisesRegex(ValueError, "must start|no pixel|ambiguous"):
                    self.run_fake(Path(temp))
                self.assertTrue(all(a == b for a, b, _ in self.session.moves))
                self.assertTrue(self.session.disabled)

    def test_discovery_uses_tot_despite_equal_hit_counts_and_rejects_close_or_sparse_signal(self):
        self.assertEqual(discovery_pixel({3: {"hits": 20000, "mean_tot": 129},
                                         2: {"hits": 20000, "mean_tot": 58}}), 3)
        self.assertEqual(discovery_pixel({3: {"hits": 1000, "mean_tot": 129},
                                         2: {"hits": 99, "mean_tot": 180}}), 3)
        for other in (129, 128, 120):
            with self.subTest(other=other), self.assertRaisesRegex(ValueError, "ambiguous"):
                discovery_pixel({3: {"hits": 1000, "mean_tot": 129},
                                 2: {"hits": 1000, "mean_tot": other}})
        for invalid in (None, float("nan"), float("inf"), 0):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "no pixel"):
                discovery_pixel({3: {"hits": 1000, "mean_tot": invalid}})

    def test_overlapping_discovery_signals_pick_higher_tot_then_scan(self):
        original_stats = lambda directory, row: self.stats[str(directory)]
        def overlapping_stats(directory, row):
            if "discovery" in str(directory):
                return {"hits": 20000 if row in (3,2) else 0,
                        "mean_tot": {3: 129, 2: 58}.get(row)}
            return original_stats(directory, row)
        with tempfile.TemporaryDirectory() as temp:
            report = run_qc(self.settings, Path(temp)/"qc", tune=90, y_min=42, y_max=50,
                            session_factory=lambda _: self.session, scan_runner=self.fake_scan,
                            stats_reader=overlapping_stats)
        self.assertTrue(report["complete"])
        self.assertEqual(report["discovered_pixel"], "r3c15")
        self.assertEqual(report["discovery"]["r2c15"]["mean_tot"], 58)

    def test_scan_bounds_and_bad_fit_stop_before_centering(self):
        with tempfile.TemporaryDirectory() as temp:
            self.session.y = 49.5
            with self.assertRaisesRegex(ValueError, "cable-clear"):
                self.run_fake(Path(temp))
            self.assertEqual(self.session.moves, [])
            self.assertTrue(self.session.disabled)
        self.session = FakeSession(self.settings)
        self.calls.clear()
        with tempfile.TemporaryDirectory() as temp, patch("laser_daq.qc.fit_center", side_effect=ValueError("bad fit")):
            with self.assertRaisesRegex(ValueError, "bad fit"):
                self.run_fake(Path(temp))
            report = json.loads((Path(temp)/"qc/qc.json").read_text())
            self.assertFalse(report["complete"])
            self.assertFalse(any(name.endswith("center") for name, *_ in self.calls))
            self.assertTrue(self.session.disabled)

    def test_invalid_options_fail_before_device_access(self):
        factory = Mock()
        with tempfile.TemporaryDirectory() as temp, self.assertRaises(ValueError):
            run_qc(replace(self.settings, row=4), Path(temp)/"qc", tune=90,
                   y_min=42, y_max=50, session_factory=factory)
        factory.assert_not_called()

    def test_shared_cli_plans_qc_without_opening_hardware(self):
        with tempfile.TemporaryDirectory() as temp:
            args = parser_for("qc").parse_args([
                "--baseline-yaml", BASELINE, "--output-dir", str(Path(temp)/"qc"),
                "--y-min", "42", "--y-max", "50", "--dry-run"])
            settings, points = plan(args, "qc")
            self.assertEqual((settings.row, settings.col), (3,15))
            self.assertEqual(points, [])
            args.y_max = 43
            with self.assertRaises(ValueError):
                plan(args, "qc")

    def test_threshold_setup_keeps_other_pixels_off_and_checks_readbacks(self):
        session = HardwareSession(self.settings)
        session.rb, session.kcu, session.etroc = Mock(), Mock(), Mock()
        registers = {}
        def write(name, value, **kwargs):
            if kwargs.get("broadcast"):
                for row in range(16):
                    for col in range(16):
                        registers[name, row, col] = value
            else:
                registers[name, kwargs["row"], kwargs["col"]] = value
        session.etroc.wr_reg.side_effect = write
        session.etroc.rd_reg.side_effect = lambda name, row, col: registers[name,row,col]
        with patch("laser_daq.session.reference.read_node", return_value=0):
            session.select_qc_pixels([3,2,1,0])
            for row in range(16):
                for col in range(16):
                    self.assertEqual(registers["DAC",row,col] != 1023, row in (0,1,2,3) and col == 15)
            session.select_qc_pixels([2])
            self.assertEqual(session.args.row, 2)
            self.assertEqual(session.settings.row, 2)
            session.disable_qc_pixels()
            self.assertTrue(all(registers["DAC",r,c] == 1023 for r in range(16) for c in range(16)))

    def test_stats_read_selected_root_hits_with_cuts(self):
        record = reference.empty_event_record(0, 0)
        record.update(row=[3,3,3,2], col=[15]*4, tot_code=[180,170,190,200], cal_code=[180,180,100,180])
        with tempfile.TemporaryDirectory() as temp:
            writer = RootEventWriter(Path(temp)/"events.root")
            self.assertTrue(writer.tree_created)  # schema is ready before acquisition starts
            writer.extend([record])
            writer.close()
            self.assertEqual(point_stats(temp, 3), {"hits": 2, "mean_tot": 175.0})

    def test_flat_convex_and_unbracketed_fits_are_rejected(self):
        for metric in (lambda x: 180, lambda x: 180+x*x, lambda x: 180-(x-2)**2):
            samples = [{"y_mm": 48.2 + i/10, "hits": 1000, "mean_tot": metric(i/10)} for i in range(-10,11)]
            with self.subTest(metric=metric), self.assertRaises(ValueError):
                fit_center(samples)


if __name__ == "__main__":
    unittest.main()
