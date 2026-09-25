"""These tests never import a device driver or open hardware."""

import argparse
from pathlib import Path
import subprocess
import sys
import unittest

from motion_safety import safe_position_mm


class MotionSafetyTests(unittest.TestCase):
    def test_allowed_targets(self):
        for value in (0, 49.54214525980231, 59.999):
            self.assertEqual(safe_position_mm(value), value)

    def test_unsafe_targets_fail_before_hardware_access(self):
        root = Path(__file__).resolve().parents[1]
        for value in ("-1", "60", "60.001", "100", "nan", "inf", "-inf"):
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
                    self.assertIn("0 <= position < 60 mm", result.stderr)
                    self.assertEqual(result.stdout, "")


if __name__ == "__main__":
    unittest.main()
