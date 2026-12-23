"""Grid geometry, homing interlocks, max-of-means maps, and angle recovery."""

import json
import hashlib
from pathlib import Path
import tempfile
import threading
from functools import partial
from dataclasses import asdict
import unittest
from unittest.mock import Mock, patch

import numpy as np

from laser_daq.config import Point, Settings
from laser_daq.session import HardwareSession
from laser_daq.yz import (fit_gaussian_pixel, fit_paraboloid, gaussian_pixel_surface,
                          grid_plan, maps_and_fit, plot_maps_background, run_yz)
from laser_daq.scan import run_scan
from laser_daq.output import write_json

BASELINE = str(Path(__file__).resolve().parents[1] /
    "results/667/2026-09-14-15-25-57/module_667_etroc_1_baseline_auto.yaml")


def report_with_peaks():
    pixels = []
    for i, plan in enumerate(grid_plan()):
        y, z = plan["center_y_mm"], round(1.2 - i * .1, 9)
        pixels.append({"pixel": f"r{plan['row']}c15", "y_mm": plan["y_mm"],
                       "z_mm": plan["z_mm"], "samples": [
                           {"requested_y_mm": y, "requested_z_mm": z,
                            "mean_tot": 200., "hits": 1000}]})
    return {"step_mm": .1, "complete": True, "pixels": pixels}


def report_with_paraboloids(z_reference=1.):
    report = report_with_peaks()
    for pixel, plan in zip(report["pixels"], grid_plan()):
        apex_y = plan["center_y_mm"] + .023
        apex_z = z_reference + .01 * (apex_y - 45.)
        pixel["samples"] = []
        for y in pixel["y_mm"]:
            for z in pixel["z_mm"]:
                u, v = y - apex_y, z - apex_z
                pixel["samples"].append({"requested_y_mm": y, "requested_z_mm": z,
                    "mean_tot": 200. - 20*u*u - 8*u*v - 30*v*v, "hits": 1000})
    return report


class YZTests(unittest.TestCase):
    def test_convolution_recovers_free_widths_and_sub_bin_center_slope(self):
        report = report_with_peaks()
        for pixel, plan in zip(report["pixels"], grid_plan()):
            cy = plan["center_y_mm"] + .023
            parameters = [5., 120., cy, 1. + .015*(cy - 45.), .8, 1., .15, .2]
            pixel["samples"] = [{"requested_y_mm": y, "requested_z_mm": z,
                "mean_tot": float(gaussian_pixel_surface(y, z, parameters)), "hits": 1000}
                for y in pixel["y_mm"] for z in pixel["z_mm"]]
        fit = maps_and_fit(report)[-1]["gaussian_step_fit"]
        self.assertTrue(fit["complete"])
        self.assertAlmostEqual(fit["slope_dz_dy"], .015, places=5)
        for surface in fit["surfaces"]:
            self.assertTrue(surface["center_identified"])
            self.assertTrue(surface["widths_identified"])
            # Widths U/V, sigmas U/V, then correlation and rotation (zero for this input).
            np.testing.assert_allclose(surface["parameters"][4:], [.8, 1., .15, .2, 0., 0.], atol=1e-4)

    def test_convolution_single_edge_does_not_claim_a_constrained_center(self):
        pixel = report_with_peaks()["pixels"][0]
        parameters = [0., 130., 46.85, -1., 1.2, 3., .2, .2]
        pixel["samples"] = [{"requested_y_mm": y, "requested_z_mm": z,
            "mean_tot": float(gaussian_pixel_surface(y, z, parameters)), "hits": 1000}
            for y in pixel["y_mm"] for z in pixel["z_mm"]]
        surface = fit_gaussian_pixel(pixel)
        self.assertTrue(surface["complete"])
        self.assertFalse(surface["center_identified"])
        self.assertFalse(surface["widths_identified"])

    def test_convolution_rejects_sparse_and_one_axis_scans(self):
        pixel = report_with_peaks()["pixels"][0]
        self.assertFalse(fit_gaussian_pixel(pixel)["complete"])
        pixel["samples"] = [{"requested_y_mm": y, "requested_z_mm": 0.,
                              "mean_tot": 100. + i, "hits": 1000}
                             for i, y in enumerate(pixel["y_mm"])]
        self.assertFalse(fit_gaussian_pixel(pixel)["complete"])

    def test_paraboloid_apex_line_recovers_sub_bin_slope_and_cross_term(self):
        report = report_with_paraboloids()
        fit = maps_and_fit(report)[-1]
        self.assertAlmostEqual(fit["slope_dz_dy"], 0.)
        apex_fit = fit["apex_fit"]
        self.assertTrue(apex_fit["complete"])
        self.assertAlmostEqual(apex_fit["slope_dz_dy"], .01)
        self.assertTrue(apex_fit["resolved_nonzero_slope_95pct"])
        for apex, plan in zip(apex_fit["apexes"], grid_plan()):
            self.assertAlmostEqual(apex["y_mm"], plan["center_y_mm"] + .023)
            self.assertAlmostEqual(apex["z_mm"], 1. + .01 * (apex["y_mm"] - 45.))
            self.assertAlmostEqual(apex["coefficients"][4], -8.)
            self.assertAlmostEqual(apex["mean_tot"], 200.)
            self.assertFalse(apex["extrapolated"])

    def test_extrapolated_apexes_are_retained_and_flagged(self):
        fit = maps_and_fit(report_with_paraboloids(z_reference=-.2))[-1]
        self.assertAlmostEqual(fit["slope_dz_dy"], 0.)
        self.assertAlmostEqual(fit["apex_fit"]["slope_dz_dy"], .01)
        self.assertTrue(all(p["extrapolated"] for p in fit["apex_fit"]["apexes"]))
        self.assertTrue(any("extrapolation" in s for s in fit["apex_fit"]["limitations"]))

    def test_paraboloid_rejects_saddle_flat_sparse_and_rank_deficient_data(self):
        pixel = report_with_paraboloids()["pixels"][0]
        for kind in ("saddle", "flat", "sparse", "line", "low_hits"):
            with self.subTest(kind=kind):
                modified = json.loads(json.dumps(pixel))
                if kind == "sparse":
                    modified["samples"] = modified["samples"][:6]
                elif kind == "line":
                    modified["samples"] = [s for s in modified["samples"] if s["requested_z_mm"] == 0.]
                elif kind == "low_hits":
                    for sample in modified["samples"]:
                        sample["hits"] = 99
                else:
                    for sample in modified["samples"]:
                        sample["mean_tot"] = (100. if kind == "flat" else
                            100. - (sample["requested_y_mm"] - 46.8)**2 + sample["requested_z_mm"]**2)
                surface = fit_paraboloid(modified)
                self.assertFalse(surface["complete"])
                self.assertIn("reason", surface)

    def test_apex_uncertainty_increases_with_bin_noise(self):
        report = report_with_paraboloids()
        rng = np.random.default_rng(17)
        for pixel in report["pixels"]:
            for sample in pixel["samples"]:
                sample["mean_tot"] += rng.normal(0., 2.)
        fit = maps_and_fit(report)[-1]["apex_fit"]
        self.assertTrue(fit["complete"])
        self.assertGreater(fit["slope_standard_error"], 0.)
        for apex in fit["apexes"]:
            self.assertGreater(apex["z_standard_error_mm"], 0.)
            self.assertTrue(np.all(np.linalg.eigvalsh(apex["apex_covariance_mm2"]) >= 0.))

    def test_resume_retains_completed_bins_and_acquires_only_missing_points(self):
        settings = Settings(baseline_yaml=BASELINE)
        session = Mock(setup_seconds=0.)
        session.__enter__ = Mock(return_value=session)
        session.__exit__ = Mock(return_value=False)
        session.prepare.side_effect = lambda p, _: {"position_mm": p.position_mm, "z_mm": p.z_mm}
        acquired = []

        def capture(session, settings, directory, check_external):
            acquired.append(str(directory))
            return {"quality_flagged": False, "final_status": {"event_cnt": 1000}}

        plan = grid_plan(half_width=.1, z_stop=0.)
        report = {"settings": asdict(settings), "step_mm": .1, "complete": False,
                  "tune": 90., "baseline_sha256": hashlib.sha256(Path(BASELINE).read_bytes()).hexdigest(),
                  "pixels": [{"pixel": f"r{p['row']}c15", "center_y_mm": p["center_y_mm"],
                              "y_mm": p["y_mm"], "z_mm": p["z_mm"], "samples": []} for p in plan]}
        kept = {"requested_y_mm": plan[0]["points"][0].position_mm, "requested_z_mm": 0.,
                "hits": 1000, "mean_tot": 150.}
        report["pixels"][0]["samples"].append(kept)
        with tempfile.TemporaryDirectory() as root, patch("laser_daq.yz.plot_maps"):
            directory = Path(root)/"scan"
            (directory/"r3c15").mkdir(parents=True)
            write_json(directory/"yz_scan.json", report)
            result = run_yz(settings, directory, half_width=.1, z_stop=0., resume=True,
                            plot_runner=Mock(),
                            stats_reader=Mock(return_value={"hits": 1000, "mean_tot": 100.}),
                            session_factory=lambda _: session,
                            scan_runner=partial(run_scan, acquire_point=capture))
            self.assertTrue(result["complete"])
            self.assertEqual(len(acquired), 11)
            self.assertEqual(result["pixels"][0]["samples"][0], kept)
            self.assertTrue((directory/"r3c15_resume_0001").is_dir())

    def test_acquisition_continues_while_prior_point_analysis_is_blocked(self):
        entered, release = threading.Event(), threading.Event()
        owner_thread = threading.get_ident()
        analyzed_threads, acquired = [], []
        session = Mock(setup_seconds=0.)
        session.__enter__ = Mock(return_value=session)
        session.__exit__ = Mock(return_value=False)
        session.prepare.side_effect = lambda p, _: {"position_mm": p.position_mm, "z_mm": p.z_mm}

        def stats(directory, row):
            analyzed_threads.append(threading.get_ident())
            entered.set()
            if not release.wait(3):
                raise AssertionError("Acquisition waited for prior analysis")
            return {"hits": 1000, "mean_tot": 100.}

        def capture(session, settings, directory, check_external):
            if acquired:
                self.assertTrue(entered.wait(3))
                # Reaching the second acquisition releases the first analysis.
                release.set()
            acquired.append(str(directory))
            check_external()
            return {"quality_flagged": False, "final_status": {"event_cnt": 1000}}

        with tempfile.TemporaryDirectory() as root, patch("laser_daq.yz.plot_maps"):
            report = run_yz(Settings(baseline_yaml=BASELINE), Path(root)/"scan",
                            plot_runner=Mock(),
                            half_width=.1, z_stop=0., stats_reader=stats,
                            session_factory=lambda _: session,
                            scan_runner=partial(run_scan, acquire_point=capture))
        self.assertTrue(report["complete"])
        self.assertEqual(len(acquired), 12)
        self.assertEqual(sum(len(p["samples"]) for p in report["pixels"]), 12)
        self.assertTrue(all(t != owner_thread for t in analyzed_threads))
        session.disable_qc_pixels.assert_called_once()
        session.__exit__.assert_called_once()

    def test_background_analysis_failure_stops_and_marks_incomplete(self):
        session = Mock(setup_seconds=0.)
        session.__enter__ = Mock(return_value=session)
        session.__exit__ = Mock(return_value=False)
        session.prepare.side_effect = lambda p, _: {"position_mm": p.position_mm, "z_mm": p.z_mm}
        capture = Mock(return_value={"quality_flagged": False, "final_status": {"event_cnt": 1000}})
        with tempfile.TemporaryDirectory() as root, patch("laser_daq.yz.plot_maps"):
            directory = Path(root)/"scan"
            with self.assertRaisesRegex(RuntimeError, "analysis failed"):
                run_yz(Settings(baseline_yaml=BASELINE), directory,
                       plot_runner=Mock(),
                       half_width=.1, z_stop=0., stats_reader=Mock(side_effect=RuntimeError("analysis failed")),
                       session_factory=lambda _: session,
                       scan_runner=partial(run_scan, acquire_point=capture))
            report = json.loads((directory/"yz_scan.json").read_text())
            self.assertFalse(report["complete"])
            self.assertIn("analysis failed", report["error"])
        session.disable_qc_pixels.assert_called_once()
        session.__exit__.assert_called_once()

    def test_inclusive_grid_and_snake_have_all_441_positions_per_pixel(self):
        for i, pixel in enumerate(grid_plan()):
            self.assertEqual(len(pixel["points"]), 441)
            self.assertEqual(len({(p.position_mm, p.z_mm) for p in pixel["points"]}), 441)
            self.assertEqual(pixel["z_mm"][0], 0)
            self.assertEqual(pixel["z_mm"][-1], 2)
            self.assertAlmostEqual(pixel["center_y_mm"], 46.867 - i * 1.3)
            self.assertEqual(pixel["points"][20].position_mm, pixel["points"][21].position_mm)

    def test_invalid_z_and_unaligned_bins_rejected(self):
        for invalid in (-.1, 50.1, float("nan")):
            with self.assertRaises(Exception):
                Point(46, 90, invalid)
        with self.assertRaises(ValueError):
            grid_plan(z_stop=2.05)
        with self.assertRaises(ValueError):
            grid_plan(row_spacing=1.35)

    def test_unhomed_jack_blocks_y_motion_and_acquisition_start(self):
        session = HardwareSession(Settings(baseline_yaml=BASELINE))
        session.kcu = Mock()
        session.rb = Mock()
        session.stage = Mock()
        session.stage.get_position.return_value = 46
        session.stage.get_status.return_value = ["homed", "enabled"]
        session.labjack = Mock()
        session.labjack.require_homed.side_effect = RuntimeError("Lab jack is not homed")
        with patch.object(session, "_open_laser"), \
                patch("laser_daq.session.reference.read_node", return_value=0):
            with self.assertRaisesRegex(RuntimeError, "not homed"):
                session.prepare(Point(46.5, 90, 1), "/tmp")
            with self.assertRaisesRegex(RuntimeError, "not homed"):
                session.start()
        session.stage.move_to.assert_not_called()
        session.labjack.move_to.assert_not_called()
        session.rb.self_trig_start.assert_not_called()

    def test_combined_map_uses_max_mean_in_overlapping_physical_bins(self):
        report = report_with_peaks()
        # Both rows have Y=46.167 in their measured windows. Unequal counts must
        # not cause pooling or selection by count.
        for pixel, mean, hits in zip(report["pixels"][:2], [150., 120.], [100, 10000]):
            pixel["samples"].append({"requested_y_mm": 46.167, "requested_z_mm": 0.,
                                     "mean_tot": mean, "hits": hits})
        _, image, ys, zs, fit = maps_and_fit(report)
        self.assertEqual(image[0, np.argmin(abs(ys - 46.167))], 150.)
        self.assertTrue(fit["complete"])
        self.assertAlmostEqual(fit["slope_dz_dy"], .1 / 1.3)
        self.assertAlmostEqual(fit["angle_deg"], np.degrees(np.arctan(.1 / 1.3)))
        self.assertFalse(fit["limitations"])

    def test_missing_signal_and_boundary_peaks_are_reported(self):
        report = report_with_peaks()
        report["pixels"][0]["samples"][0]["requested_z_mm"] = 0
        self.assertTrue(maps_and_fit(report)[-1]["limitations"])
        report["pixels"][0]["samples"] = []
        self.assertFalse(maps_and_fit(report)[-1]["complete"])

    def test_exported_root_histograms_have_point_one_mm_bins_and_fit(self):
        import uproot
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            write_json(path / "yz_scan.json", report_with_peaks())
            plot_maps_background(path)
            fit = json.loads((path / "angle_fit.json").read_text())
            self.assertTrue(fit["complete"])
            self.assertTrue((path / "mean_tot_per_pixel.png").is_file())
            self.assertTrue((path / "mean_tot_combined_max.png").is_file())
            with uproot.open(path / "mean_tot_maps.root") as file:
                hist = file["mean_tot_r3c15"]
                self.assertEqual(hist.values().shape, (21, 21))
                for axis in hist.axes:
                    np.testing.assert_allclose(np.diff(axis.edges()), .1, atol=1e-12)
            self.assertEqual(len(json.loads((path / "angle_fit.json").read_text())["peaks"]), 4)

    def test_paraboloid_comparison_is_exported(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root)
            write_json(path / "yz_scan.json", report_with_paraboloids(z_reference=-.2))
            plot_maps_background(path)
            fit = json.loads((path / "angle_fit.json").read_text())
            self.assertAlmostEqual(fit["apex_fit"]["slope_dz_dy"], .01)
            self.assertTrue((path / "mean_tot_combined_max.pdf").is_file())
            self.assertTrue((path / "mean_tot_gaussian_step_profiles.png").is_file())
            self.assertEqual(len(fit["gaussian_step_fit"]["surfaces"]), 4)


if __name__ == "__main__":
    unittest.main()
