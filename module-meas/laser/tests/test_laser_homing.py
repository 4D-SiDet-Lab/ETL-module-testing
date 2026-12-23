"""Offline history and calibration tests; no hardware access."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import laser_homing as homing


class HomingHistoryTests(unittest.TestCase):
    def test_calibration_dates_and_channel_isolation(self):
        with tempfile.TemporaryDirectory() as directory:
            history = Path(directory) / 'history.json'
            pixels = Path(directory) / 'pixels.json'
            with patch.object(homing, 'HOMING_FILE', history):
                homing.record_home(1, '2026-09-23T12:01:00-05:00')
                for measured, accepted in (
                    (None, False),
                    ('2026-09-10T12:00:00-05:00', False),
                    ('2026-09-23T17:01:00+00:00', True),
                    ('2026-09-24T12:00:00-05:00', True),
                    ('2026-09-24T12:00:00', False),
                    ('invalid', False),
                ):
                    data = {'pixels': {'r4c15': {'measured_at': measured}}}
                    pixels.write_text(json.dumps(data))
                    if accepted:
                        self.assertEqual(homing.load_pixel_positions(pixels), data)
                    else:
                        with self.assertRaisesRegex(ValueError, 'Deprecated'):
                            homing.load_pixel_positions(pixels)
                with self.assertRaisesRegex(ValueError, 'No valid homing date'):
                    homing.load_pixel_positions(pixels, channel=2)
                homing.record_home(2, None)
                self.assertEqual(homing.read_history()['channels']['1']['homed_at'],
                                 '2026-09-23T12:01:00-05:00')
                homing.record_home(1, None)
                with self.assertRaisesRegex(ValueError, 'No valid homing date'):
                    homing.load_pixel_positions(pixels)

    def test_missing_history_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.object(homing, 'HOMING_FILE', Path(directory) / 'missing.json'):
                with self.assertRaisesRegex(ValueError, 'Cannot read homing history'):
                    homing.read_history()
