"""These tests never import a device driver or open hardware."""

import argparse
from pathlib import Path
import subprocess
import sys
import unittest

from motion_safety import TRAVEL_MAX_MM, check_position_mm, check_xy_move, safe_position_mm


class MotionSafetyTests(unittest.TestCase):
    def test_allowed_targets(self):
        for value in (0, 49.54214525980231, 60, 99.999):
            self.assertEqual(safe_position_mm(value), value)

    def test_unsafe_targets_fail_before_hardware_access(self):
        root = Path(__file__).resolve().parents[1]
        for value in ("-1", "100", "100.001", "150", "nan", "inf", "-inf"):
            with self.subTest(value=value):
                with self.assertRaises(argparse.ArgumentTypeError):
                    safe_position_mm(value)
                for script, option in (
                    ("dy_motion_v1.py", "--move"),
                    ("dy_laser_self_trigger_standalone_v12.py", "--move_y"),
                    ("dy_laser_self_trigger_standalone_v12.py", "--move"),
                ):
                    result = subprocess.run(
                        [sys.executable, str(root / script), f"{option}={value}"],
                        capture_output=True, text=True, cwd=root,
                    )
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("0 <= position < 100 mm", result.stderr)
                    self.assertEqual(result.stdout, "")

    def test_each_axis_has_a_limit(self):
        self.assertEqual(TRAVEL_MAX_MM, {1: 100.0, 2: 97.5})
        self.assertEqual(check_position_mm("99.5", 1), 99.5)
        self.assertEqual(check_position_mm("97.4", 2), 97.4)
        for value, channel in (("100", 1), ("97.5", 2), ("99.5", 2)):
            with self.subTest(value=value, channel=channel), self.assertRaises(argparse.ArgumentTypeError):
                check_position_mm(value, channel)

    def test_x_axis_move_past_limit_fails_before_hardware_access(self):
        root = Path(__file__).resolve().parents[1]
        result = subprocess.run(
            [sys.executable, str(root / "dy_motion_v1.py"), "--axis", "x", "--move", "97.5"],
            capture_output=True, text=True, cwd=root,
        )
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn("X position 97.5 out of range: must be finite and 0 <= position < 97.5 mm", result.stderr)
        self.assertEqual(result.stdout, "")

    def test_keep_out_corners(self):
        Y, X = 1, 2
        allowed = [  # (channel, target, x, y)
            (Y, 89.999, 60, 10), (Y, 99.9, 49.999, 10), (Y, 74.999, 95, 10),
            (Y, 89.999, 90.0 - 1e-9, 10), (X, 97.4, 10, 74.999), (X, 49.999, 10, 95),
            (X, 10, 95, 74.9), (Y, 0, 60, 89.9),
        ]
        for channel, target, x, y in allowed:
            with self.subTest(channel=channel, target=target, x=x, y=y):
                self.assertEqual(check_xy_move(channel, target, x, y), target)
        refused = [
            (Y, 90, 50, 10), (Y, 90, 90, 10), (Y, 95, 70, 10),   # first corner, inclusive edges
            (Y, 75, 90, 10), (Y, 80, 97, 10),                    # second corner, inclusive edges
            (X, 50, 10, 90), (X, 70, 10, 95),                    # X into the first corner
            (X, 90, 10, 75), (X, 95, 10, 80),                    # X into the second corner
            (X, 97, 40, 92),                                     # X path crosses the corner
            (Y, 10, 60, 95), (X, 10, 95, 80),                    # already inside: no moves
        ]
        for channel, target, x, y in refused:
            with self.subTest(channel=channel, target=target, x=x, y=y), self.assertRaises(ValueError):
                check_xy_move(channel, target, x, y)
        with self.assertRaises(ValueError):
            check_xy_move(Y, 10, float("nan"), 10)


if __name__ == "__main__":
    unittest.main()
