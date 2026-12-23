"""LabJack home history; live controller status remains authoritative."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile

HOMING_FILE = Path(__file__).resolve().parent / "labjack_homing.json"


def record_home(serial, model, homed_at):
    data = json.loads(HOMING_FILE.read_text()) if HOMING_FILE.exists() else {
        "schema_version": 1, "devices": {}}
    data["devices"][str(serial)] = {"model": model, "homed_at": homed_at,
                                  "source": "labjack_controller.LabJack.home"}
    fd, name = tempfile.mkstemp(prefix=".labjack_homing-", dir=HOMING_FILE.parent)
    try:
        with os.fdopen(fd, "w") as output:
            json.dump(data, output, indent=2)
            output.write("\n")
        os.replace(name, HOMING_FILE)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def home_timestamp():
    return datetime.now(timezone.utc).isoformat()
