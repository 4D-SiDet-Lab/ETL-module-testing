"""Homing history and calibration validity; importing this opens no hardware."""

from datetime import datetime, timezone
import json
from pathlib import Path
import os
import tempfile


HOMING_FILE = Path(__file__).resolve().parent / "laser_homing.json"
HOME_INSTRUCTION = "Laser is not currently homed. Run dy_motion_v1.py --home."


def require_homed(stage, channel=1):
    status = stage.get_status(channel=channel)
    if "homed" not in status or "homing" in status:
        raise RuntimeError(HOME_INSTRUCTION)


def read_history():
    try:
        return json.loads(HOMING_FILE.read_text())
    except (OSError, ValueError) as exc:
        raise ValueError(f"Cannot read homing history {HOMING_FILE}; "
                         "saved pixel positions cannot be used.") from exc


def record_home(channel, homed_at, source="dy_motion_v1.py --home"):
    """Atomically update one channel; None invalidates it before homing starts."""
    data = read_history() if HOMING_FILE.exists() else {"schema_version": 1, "channels": {}}
    data["channels"][str(channel)] = {"homed_at": homed_at, "source": source}
    fd, name = tempfile.mkstemp(prefix=".laser_homing-", dir=HOMING_FILE.parent)
    try:
        with os.fdopen(fd, "w") as output:
            json.dump(data, output, indent=2)
            output.write("\n")
        os.replace(name, HOMING_FILE)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def timestamp(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("Timestamp must include a timezone")
    return parsed


def load_pixel_positions(path, channel=1):
    """Reject stale/undated calibrations using measurement time, never file mtime."""
    data = json.loads(Path(path).read_text())
    try:
        homed_at = timestamp(read_history()["channels"][str(channel)]["homed_at"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("No valid homing date for this channel; saved pixel positions "
                         "cannot be used. Run dy_motion_v1.py --home.") from exc
    valid = {}
    for key, pixel in data["pixels"].items():
        try:
            measured_at = timestamp(pixel.get("measured_at", data.get("measured_at")))
            current = homed_at <= measured_at <= datetime.now(timezone.utc)
        except (TypeError, ValueError):
            current = False
        if current and not pixel.get("deprecated", False):
            valid[key] = pixel
    if len(valid) != len(data["pixels"]):
        stale = sorted(set(data["pixels"]) - set(valid))
        raise ValueError(f"Deprecated pixel locations in {path}: {', '.join(stale)}. "
                         f"Locations must have a timezone-qualified measured_at on or after "
                         f"the latest homing ({homed_at.isoformat()}). Repeat the position scan.")
    return data
