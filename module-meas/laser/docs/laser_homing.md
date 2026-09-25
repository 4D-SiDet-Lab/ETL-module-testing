Laser motion checks the controller's live `homed` status before moving. If it
is not homed, motion exits and asks the operator to run
`dy_motion_v1.py --home`. The history file alone does not authorize movement.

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
