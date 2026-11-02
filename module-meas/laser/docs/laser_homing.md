Laser motion checks the controller's live `homed` status before moving. If it
is not homed, motion exits and asks the operator to run
`dy_motion_v1.py --home --channel N`. The history file alone does not authorize movement.

The BSC203 stage uses channel 1 for Y and channel 2 for X. `--axis y` and
`--axis x` are aliases for `--channel 1` and `--channel 2`:

```bash
.venv/bin/python dy_motion_v1.py --home --axis y
.venv/bin/python dy_motion_v1.py --home --axis x
```

After a power loss the BSC203 reverts to a stored max move velocity of about
6e-5 mm/s (raw 1280), so `--home` also sets that channel's max velocity to
5 mm/s (raw 109936640; acceleration is left at 0.86 mm/s²) and verifies the
readback before saving the homing record. The setting is not written to the
controller's flash; re-homing after every power loss restores it.

Each channel must also be enabled with its front-panel button on the APT
controller (light green). The stage has no encoder, so a disabled channel still
counts steps and reports moves and homing as complete without the stage moving.
The controller's status bit 31 (`enabled`) follows the button; this was confirmed
on 2026-10-28 by turning both channels off (status `0x80101400` → `0x00101400`).
`--home` refuses a disabled channel without invalidating its saved homing record.
After re-enabling a channel, re-home it, since its position may have shifted
while the drive was off.

Each channel is locked independently: a move on either axis is refused unless
that channel reports `enabled`, `homed` and a 5 mm/s max velocity. `laser_daq` scans move only Y, but they refuse Y
motion and trigger start unless both X and Y are homed, stationary, and at 5 mm/s
(and, for Z scans, the lab jack is homed).

`laser_homing.json` records homing completion by channel. Channel 1 was seeded
from the operator's report: September 23, 2026 at 12:01 PM America/Chicago.
No hardware command was used to create that record.

An explicit `--home` performs homing even if the controller already reports
homed, and writes a new UTC completion timestamp after verifying success.
It invalidates that channel's previous record before starting, so interrupted
or failed homing cannot leave old calibrations usable. Do not run it merely
to refresh the file when the stage is already aligned.

Both tune-scan entry points validate saved pixel positions against the current
channel's homing timestamp. Each pixel must include `measured_at`, an ISO 8601
timestamp with timezone, for example `2026-09-24T14:30:00-05:00`. A top-level
`measured_at` can apply to all pixels. This must describe the original position
measurement, never the fit/export time or a copied file's modification time.
Use the earliest measurement time if a fit combines multiple measurements.

Older, undated, explicitly deprecated, or future-dated locations are rejected
before scan execution. Existing files are retained for historical analysis.
Repeat the position measurement after homing to obtain valid locations.
For a measured position that has not yet been saved, the legacy `tune_scan.py`
accepts `--position Y_MM`; it validates the 0 <= Y < 60 mm motion range.
The historical fit exporter preserves a scan's `measured_at` when supplied;
its existing undated September scans export as deprecated.
