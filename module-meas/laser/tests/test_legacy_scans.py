"""Offline checks for the original scan entry points."""

import contextlib
import io
import runpy
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


class LegacyScanTests(unittest.TestCase):
    def test_position_scan_keeps_v12_acquisition_path(self):
        with patch("os.system") as system, contextlib.redirect_stdout(io.StringIO()):
            runpy.run_path(str(ROOT / "position_y_scan.py"), run_name="__main__")
        commands = [call.args[0] for call in system.call_args_list]
        acquisitions = [command for command in commands if command.startswith("python3 dy_laser")]
        self.assertTrue(acquisitions)
        self.assertTrue(all("--move " in command and "--output-dir laser_self_trigger/" in command
                            for command in acquisitions))

    def test_tune_scan_accepts_explicit_measured_position(self):
        argv = ["tune_scan.py", "--start", "0", "--midpoint", "0", "--end", "0",
                "--position", "49.5"]
        with patch.object(sys, "argv", argv), patch("os.system") as system, \
                contextlib.redirect_stdout(io.StringIO()):
            runpy.run_path(str(ROOT / "tune_scan.py"), run_name="__main__")
        commands = [call.args[0] for call in system.call_args_list]
        self.assertEqual(sum(command.startswith("python3 dy_laser") for command in commands), 1)
        self.assertIn("--move 49.5 --tune 0.0", commands[0])

    def test_tune_scan_rejects_unsafe_position_before_acquisition(self):
        argv = ["tune_scan.py", "--position", "100"]
        with patch.object(sys, "argv", argv), patch("os.system") as system, \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                runpy.run_path(str(ROOT / "tune_scan.py"), run_name="__main__")
        system.assert_not_called()
