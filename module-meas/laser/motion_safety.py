"""Travel envelope for this laser setup; validate before opening hardware."""

import argparse
import math


def positive_timeout(value):
    timeout = float(value)
    if not math.isfinite(timeout) or timeout <= 0:
        raise argparse.ArgumentTypeError("Timeout must be finite and positive")
    return timeout


def safe_position_mm(value):
    position = float(value)
    if not math.isfinite(position) or not 0 <= position < 60.0:
        raise argparse.ArgumentTypeError("Laser position must be finite and 0 <= position < 60 mm")
    return position
