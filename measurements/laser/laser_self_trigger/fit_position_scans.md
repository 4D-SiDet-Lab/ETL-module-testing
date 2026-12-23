# Exporting pixel positions

Run from the repository root:

```bash
python laser_self_trigger/fit_position_scans.py --moduleid 667
```

The script fits the six configured September scans, produces the existing plots
and comparison table, and writes `outputs/667/pixel_positions.json`. The module
ID defaults to `667`, matching the current scan scripts. The output path is
relative to the repository root regardless of the working directory. Rerunning
replaces this module's position file with the current set of fitted pixels.

The JSON contains measured stage Y positions in millimeters, keyed by pixel
(`r4c15`, for example), with separate `TOT1` and `TOT2` maxima. It includes the
source scan and fit method. It does not extrapolate unmeasured pixels or provide
X coordinates. Positions apply to the stage alignment used for those scans.

Other commands can read a fitted position using the standard library:

```python
import json
from pathlib import Path

module_id, row, col = 667, 4, 15
data = json.loads(
    Path(f"outputs/{module_id}/pixel_positions.json").read_text()
)
position_y_mm = data["pixels"][f"r{row}c{col}"]["position_y_mm"]["TOT1"]
```

Choose `TOT2` instead to use the second pulse's fit. Missing pixel keys raise
`KeyError`, rather than substituting an unmeasured position.
