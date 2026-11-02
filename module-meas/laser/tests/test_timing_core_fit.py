"""Regression checks for timing-core contamination by rare distant pairs."""

import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np


SCRIPT = Path(__file__).resolve().parents[1] / "laser_self_trigger/l1diff0_check_final_with_deltatot_update.py"
SPEC = importlib.util.spec_from_file_location("timing_analysis", SCRIPT)
timing = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(timing)


class TimingCoreFitTests(unittest.TestCase):
    def test_distant_pair_does_not_widen_core(self):
        values = np.random.default_rng(17).normal(-0.2, 0.04, 20000)
        clean = timing.fit_core(values)
        contaminated = timing.fit_core(np.append(values, -5.62))
        self.assertEqual(contaminated["n_outliers"], clean["n_outliers"] + 1)
        self.assertAlmostEqual(contaminated["sigma_ps"], clean["sigma_ps"], delta=0.02)
        self.assertGreater(contaminated["rms"], clean["rms"])
        self.assertAlmostEqual(contaminated["core_rms_ns"], clean["core_rms_ns"])

    def test_peak_display_has_multiple_bins_and_reports_hidden_tail(self):
        values = np.append(np.random.default_rng(17).normal(-0.2, 0.04, 20000), -5.62)
        fit = timing.fit_core(values)
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(timing.plt, "close"):
                timing.plot_fit_hist(values, fit, "Time [ns]", "Test", Path(directory) / "plot.png", bins=19)
            fig = timing.plt.gcf()
            ax = fig.axes[0]
            self.assertLess(ax.get_xlim()[1] - ax.get_xlim()[0], 0.5)
            self.assertGreater(sum(patch.get_height() > 100 for patch in ax.patches[:19]), 5)
            self.assertTrue(any("1 pairs outside display" in text.get_text() for text in ax.texts))
            timing.plt.close(fig)

    def test_degenerate_input_has_no_resolution(self):
        self.assertIsNone(timing.fit_core(np.ones(100)))
        self.assertIsNone(timing.fit_core([np.nan, np.inf, 1]))


if __name__ == "__main__":
    unittest.main()
