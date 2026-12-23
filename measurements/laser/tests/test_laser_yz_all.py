"""Offline tests for all-row Y–Z scans: centers, order, references, X guard, diagnostics."""

from functools import partial
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import dy_laser_self_trigger_standalone_v12 as reference_daq
from laser_daq.config import Settings
from laser_daq.output import write_json
from laser_daq.root_writer import RootEventWriter
from laser_daq.scan import run_scan
from laser_daq.yz import (alternating_order, diagnose, grid_plan, local_peak_fits, maps_and_fit,
                          point_diagnostics, run_yz)

BASELINE = str(Path(__file__).resolve().parents[1] /
    "results/667/2026-09-14-15-25-57/module_667_etroc_1_baseline_auto.yaml")
TILT = .02  # dZ/dY of the synthetic peak ridge


class FakeSession:
    setup_seconds = 0.

    def __init__(self):
        self.selected, self.moves, self.x = [], [], 12.345
        self.row = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def require_axes_homed(self):
        pass

    def x_readback(self):
        return self.x

    def temperatures(self):
        return {"rb_t_VTRX": 31.5}

    def select_qc_pixels(self, rows):
        self.row = rows[0]
        self.selected.append(tuple(rows))

    def prepare(self, point, directory):
        self.moves.append((self.row, point.position_mm, point.z_mm))
        return {"position_mm": point.position_mm, "z_mm": point.z_mm, "time_unix": 1e9 + len(self.moves),
                "laser_head_temp_c": 22.3}

    def disable_qc_pixels(self):
        pass


def capture(session, settings, directory, check_external):
    check_external()
    return {"quality_flagged": False, "final_status": {"event_cnt": 1000}}


def stats(directory, row):
    return {"hits": 1000, "mean_tot": 100.}


class AllRowsTests(unittest.TestCase):
    def test_centers_snap_to_shared_grid_in_given_order(self):
        self.assertEqual(alternating_order(range(6)), [0, 5, 1, 4, 2, 3])
        plan = grid_plan(centers={0: 38.4043, 15: 57.8638, 1: 39.7277}, half_width=1.,
                         z_start=8.925012, z_stop=10.925012, tune=96.4)
        self.assertEqual([p["row"] for p in plan], [0, 15, 1])
        self.assertEqual([p["center_y_mm"] for p in plan], [38.4, 57.9, 39.7])
        self.assertEqual((plan[0]["y_mm"][0], plan[0]["y_mm"][-1]), (37.4, 39.4))
        self.assertEqual(len(plan[0]["points"]), 441)
        self.assertEqual(plan[0]["z_mm"][-1], 10.925012)
        with self.assertRaises(ValueError):
            grid_plan(centers={16: 40.})

    def test_references_interleave_and_x_is_only_read(self):
        session = FakeSession()
        with tempfile.TemporaryDirectory() as root, patch("laser_daq.yz.plot_maps"), \
                patch("laser_daq.yz.diagnose"):
            report = run_yz(Settings(baseline_yaml=BASELINE, row=0), Path(root) / "scan",
                            centers={0: 38.4, 15: 57.9, 1: 39.7}, half_width=.1, z_start=9.9, z_stop=10.,
                            tune=96.4, reference={"row": 0, "y_mm": 38.4043, "z_mm": 9.925, "every": 4},
                            stats_reader=stats, plot_runner=Mock(), session_factory=lambda _: session,
                            scan_runner=partial(run_scan, acquire_point=capture))
            saved = json.loads((Path(root) / "scan/yz_scan.json").read_text())
            self.assertTrue((Path(root) / "scan/references/ref_0006").is_dir())
            self.assertTrue((Path(root) / "scan/r15c15_part01").is_dir())
        self.assertTrue(report["complete"] and saved["complete"])
        self.assertEqual(report["pixel_order"], ["r0c15", "r15c15", "r1c15"])
        # 6 points per pixel in parts of 4 + 2: two references per pixel, plus one at the end.
        labels = [r["label"] for r in report["references"]]
        self.assertEqual(len(labels), 7)
        self.assertEqual(labels[-1], "end")
        self.assertEqual(labels[2], "before r15c15 part 0")
        self.assertTrue(all(r["requested_y_mm"] == 38.4043 and r["temperatures"] == {"rb_t_VTRX": 31.5}
                            and r["mean_tot"] == 100. for r in report["references"]))
        reference_moves = [m for m in session.moves if m[1] == 38.4043]
        self.assertEqual(len(reference_moves), 7)
        self.assertTrue(all(m[0] == 0 and m[2] == 9.925 for m in reference_moves))
        self.assertEqual(sum(len(p["samples"]) for p in report["pixels"]), 18)
        self.assertTrue(all("time_unix" in s and s["laser_head_temp_c"] == 22.3
                            for p in report["pixels"] for s in p["samples"]))
        self.assertEqual([x["x_mm"] for x in report["x_readback_mm"]], [12.345, 12.345])
        self.assertTrue(report["x_unchanged"])

    def test_x_channel_is_never_the_scanned_axis(self):
        factory = Mock()
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaisesRegex(ValueError, "X .channel 2. is never commanded"):
                run_yz(Settings(baseline_yaml=BASELINE, stage_channel=2), Path(root) / "scan",
                       session_factory=factory)
        factory.assert_not_called()

    def test_in_run_plot_failure_is_recorded_not_fatal(self):
        with tempfile.TemporaryDirectory() as root, patch("laser_daq.yz.plot_maps"), \
                patch("laser_daq.yz.diagnose"):
            report = run_yz(Settings(baseline_yaml=BASELINE, row=0), Path(root) / "scan",
                            centers={0: 38.4, 1: 39.7}, half_width=.1, z_start=9.9, z_stop=9.9,
                            tune=96.4, stats_reader=stats, session_factory=lambda _: FakeSession(),
                            plot_runner=Mock(side_effect=RuntimeError("plot timeout")),
                            scan_runner=partial(run_scan, acquire_point=capture))
        self.assertTrue(report["complete"])
        self.assertEqual(len(report["plot_errors"]), 2)

    def synthetic_report(self, rows=range(16)):
        """Peak ridge tilted by TILT in Y–Z; peak TOT falls with row."""
        report = {"complete": True, "step_mm": .1, "pixels": [], "references": []}
        centers = {row: 38.4 + 1.3 * row for row in rows}
        for i, (row, plan) in enumerate(zip(rows, grid_plan(centers=centers, half_width=1., z_start=8.9,
                                                            z_stop=10.9, tune=96.4))):
            yc, zc, peak = plan["center_y_mm"] + .03, 9.9 + TILT * (plan["center_y_mm"] - 48.), 100 - row
            samples = [{"requested_y_mm": p.position_mm, "requested_z_mm": p.z_mm, "hits": 20000,
                        "time_unix": 1e9 + 3600 * i,
                        "mean_tot": peak - 30 * (p.position_mm - yc) ** 2 - 20 * (p.z_mm - zc) ** 2}
                       for p in plan["points"]]
            report["pixels"].append({"pixel": f"r{row}c15", "y_mm": plan["y_mm"], "z_mm": plan["z_mm"],
                                     "samples": samples})
        report["references"] = [{"time_unix": 1e9 + 3600 * h, "mean_tot": 100 - .5 * h, "laser_head_temp_c": 22.}
                                for h in range(8)]
        return report

    def test_sixteen_pixel_fits_and_local_apex_recover_tilt(self):
        report = self.synthetic_report()
        _, combined, ys, _, fit = maps_and_fit(report)
        self.assertTrue(fit["complete"])  # was hard-wired to four pixels
        self.assertEqual(len(fit["peaks"]), 16)
        self.assertTrue(fit["apex_fit"]["complete"])
        self.assertAlmostEqual(fit["apex_fit"]["slope_dz_dy"], TILT, places=6)
        fits = local_peak_fits(report)
        self.assertTrue(all(f["complete"] for f in fits))
        self.assertAlmostEqual(fits[3]["mean_tot"], 97., places=6)
        self.assertEqual(fits[3]["row"], 3)

    def test_diagnose_reports_tilt_row_trend_and_drift(self):
        with tempfile.TemporaryDirectory() as root:
            write_json(Path(root) / "yz_scan.json", self.synthetic_report())
            result = diagnose(root)
            self.assertTrue((Path(root) / "yz_diagnostics.png").exists())
            self.assertTrue((Path(root) / "yz_diagnostics.json").exists())
        self.assertAlmostEqual(result["apex_z_vs_y"]["slope"], TILT, places=6)
        self.assertTrue(result["apex_z_vs_y"]["resolved_nonzero_slope_95pct"])
        self.assertAlmostEqual(result["apex_tot_vs_row"]["slope"], -1., places=6)
        self.assertAlmostEqual(result["reference_tot_vs_hours"]["slope"], -.5, places=6)

    def test_point_diagnostics_matches_point_stats_and_saves_histograms(self):
        record = reference_daq.empty_event_record(0, 0)
        record.update(row=[3, 3, 3, 3, 2], col=[15] * 5, tot_code=[180, 170, 190, 300, 200],
                      toa_code=[100, 300, 500, 12, 100], cal_code=[180, 180, 100, 460, 180])
        with tempfile.TemporaryDirectory() as temp:
            writer = RootEventWriter(Path(temp) / "events.root")
            writer.extend([record])
            writer.close()
            result = point_diagnostics(temp, 3)
            saved = json.loads((Path(temp) / "diagnostics.json").read_text())
        self.assertEqual((result["hits"], result["mean_tot"]), (2, 175.))
        self.assertEqual((result["hits_all"], result["odd_cal_hits"]), (4, 1))
        self.assertEqual(result["toa_mean"], 200.)
        self.assertEqual(sum(saved["tot_histogram"]["counts"]), 2)
        self.assertEqual(saved["mean_tot_by_toa_bin"]["hits"][:3], [1, 0, 1])
        self.assertNotIn("tot_vs_toa_slope", result)  # needs more than 10 accepted hits


if __name__ == "__main__":
    unittest.main()
