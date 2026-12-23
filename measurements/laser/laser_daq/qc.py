"""Adaptive four-pixel QC, using the existing session, scans, and ROOT output."""

from contextlib import nullcontext
from dataclasses import asdict, replace
import math
from pathlib import Path
import time

import numpy as np

from motion_safety import safe_position_mm
from .config import Point
from .output import write_json
from .scan import run_scan
from .session import HardwareSession

ROWS = (3, 2, 1, 0)
HALF_WIDTH_MM = 1.0
STEP_MM = 0.1
DISCOVERY_TOT_MARGIN = 0.10


def discovery_pixel(measurements):
    """Select by accepted mean TOT; require a 10% lead over the runner-up."""
    candidates = sorted(
        ((sample["mean_tot"], row) for row, sample in measurements.items()
         if sample["hits"] >= 100 and sample["mean_tot"] is not None
         and math.isfinite(sample["mean_tot"]) and sample["mean_tot"] > 0),
        reverse=True)
    if not candidates:
        raise ValueError("Discovery has no pixel with sufficient accepted hits and finite mean TOT")
    highest, row = candidates[0]
    if len(candidates) > 1 and highest <= candidates[1][0] * (1 + DISCOVERY_TOT_MARGIN):
        raise ValueError("Discovery mean TOT is ambiguous: highest must exceed runner-up by more than 10%")
    return row


def scan_positions(anchor):
    """21 inclusive samples, descending Y; offsets are integer multiples."""
    steps = round(HALF_WIDTH_MM / STEP_MM)
    return [round(anchor + (steps - i) * STEP_MM, 9) for i in range(2 * steps + 1)]


def fit_center(samples):
    """Fit signal-bearing mean TOT samples; reject unbracketed/flat peaks."""
    valid = [s for s in samples if s["hits"] >= 100
             and s["mean_tot"] is not None
             and math.isfinite(s["mean_tot"])]
    if len(valid) < 5:
        raise ValueError("Insufficient signal-bearing scan samples")
    origin = max(valid, key=lambda s: s["mean_tot"])["y_mm"]
    # Avoid fitting the no-signal wings to a quadratic.
    selected = [s for s in valid if abs(s["y_mm"] - origin) <= 0.5 + 1e-9]
    if len(selected) < 5:
        raise ValueError("Insufficient samples around the TOT maximum")
    x = np.array([s["y_mm"] - origin for s in selected])
    y = np.array([s["mean_tot"] for s in selected])
    if len(np.unique(x)) < 5:
        raise ValueError("Insufficient distinct scan positions")
    a, b, c = np.polyfit(x, y, 2)
    if not np.isfinite([a, b, c]).all() or a >= -1e-8:
        raise ValueError("Quadratic has no resolved maximum")
    offset = float(-b / (2 * a))
    if not float(x.min()) < offset < float(x.max()):
        raise ValueError("Quadratic maximum is not bracketed by samples")
    variance = float(np.sum((y - y.mean()) ** 2))
    residual = float(np.sum((y - np.polyval([a, b, c], x)) ** 2))
    r_squared = 1 - residual / variance if variance > 0 else 0.0
    if r_squared < 0.9:
        raise ValueError("Quadratic fit R-squared below 0.9")
    return {"center_y_mm": round(origin + offset, 9),
            "origin_y_mm": origin, "coefficients_a_b_c": [float(a), float(b), float(c)],
            "n_fit": len(selected), "n_excluded": len(samples) - len(selected),
            "r_squared": r_squared, "metric": "mean TOT code"}


def validate_qc(settings, y_min, y_max, scan_duration):
    safe_position_mm(y_min)
    safe_position_mm(y_max)
    if settings.row != 3 or settings.col != 15:
        raise ValueError("QC starts at r3c15 and measures rows 3,2,1,0 only")
    if y_max - y_min < 2 or not math.isfinite(scan_duration) or not 0 < scan_duration <= settings.timeout:
        raise ValueError("QC needs a >=2 mm cable-clear interval and 0 < scan-duration <= timeout")
    args = settings.reference_args()
    for row in ROWS:
        dac = args._applied_dac_map[row][15]
        if not 0 <= dac < 1023:
            raise ValueError(f"QC active DAC invalid for r{row}c15")


def point_stats(directory, row):
    """Mean TOT of selected-pixel hits with the existing CAL/TOT range cuts."""
    import awkward as ak
    import uproot

    with uproot.open(Path(directory) / "events.root", handler=uproot.source.file.MemmapSource) as root:
        data = root["Events"].arrays(["row", "col", "tot_code", "cal_code"])
    selected = ((data.row == row) & (data.col == 15) & (data.cal_code > 160)
                & (data.cal_code < 200) & (data.tot_code > 0) & (data.tot_code < 300))
    tot = ak.to_numpy(ak.flatten(data.tot_code[selected]))
    return {"hits": len(tot), "mean_tot": float(tot.mean()) if len(tot) else None}


def run_qc(settings, directory, *, tune, y_min, y_max, scan_duration=1.0, analysis=True,
           session_factory=HardwareSession, scan_runner=run_scan, stats_reader=point_stats):
    """The only new orchestration: adaptively choose rows and scan positions."""
    validate_qc(settings, y_min, y_max, scan_duration)
    Point(y_min, tune)  # validate TUNE before devices/output
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=False)
    report = {"schema_version": 1, "complete": False, "settings": asdict(settings),
              "y_limits_mm": [y_min, y_max], "tune": tune, "scan_duration": scan_duration,
              "discovery": {}, "discovery_tot_margin": DISCOVERY_TOT_MARGIN,
              "pixels": [], "metric": "mean TOT code, CAL (160,200), TOT (0,300), both pulses"}
    write_json(directory / "qc.json", report)
    start = time.monotonic()

    def check_positions(positions):
        for position in positions:
            safe_position_mm(position)
            if not y_min <= position <= y_max:
                raise ValueError(f"Y={position} outside cable-clear interval [{y_min}, {y_max}]")

    try:
        with session_factory(settings) as session:
            try:
                anchor = session.current_position()
                check_positions([anchor, *scan_positions(anchor)])
                report["initial_y_mm"] = anchor

                def collect(name, positions, row, *, centered=False):
                    check_positions(positions)
                    current = replace(settings, row=row)
                    if not centered:
                        current = replace(current, max_events=None, duration=scan_duration)
                    manifest = scan_runner(current, [Point(p, tune) for p in positions],
                                           directory / name, analysis=analysis and centered,
                                           session_factory=lambda _: nullcontext(session))
                    # All points must finish cleanly before interpreting their signal.
                    return [{"y_mm": item["state"]["position_mm"], **stats_reader(item["directory"], row)}
                            for item in manifest["points"]]

                discovery = {}
                for row in ROWS:
                    session.select_qc_pixels([row])
                    sample = collect(f"r{row}c15_discovery", [anchor], row)[0]
                    discovery[row] = sample
                    report["discovery"][f"r{row}c15"] = sample
                    write_json(directory / "qc.json", report)
                selected_row = discovery_pixel(discovery)
                report["discovered_pixel"] = f"r{selected_row}c15"
                if selected_row != 3:
                    raise ValueError(f"Discovery selected r{selected_row}c15; this decreasing-Y run must start on r3c15")
                for row in ROWS:
                    positions = scan_positions(anchor)
                    check_positions(positions)  # full sweep before approach to next row
                    session.select_qc_pixels([row])
                    if row != 3 and collect(f"r{row}c15_probe", [anchor], row)[0]["hits"] < 100:
                        raise ValueError(f"No r{row}c15 signal at previous center minus 1.3 mm")
                    samples = collect(f"r{row}c15_scan", positions, row)
                    fit = fit_center(samples)
                    center = fit["center_y_mm"]
                    if report["pixels"] and center >= report["pixels"][-1]["fit"]["center_y_mm"]:
                        raise ValueError("Fitted row centers must decrease in Y")
                    measurement = collect(f"r{row}c15_center", [center], row, centered=True)[0]
                    if measurement["hits"] < 100:
                        raise ValueError("Insufficient signal at fitted center")
                    report["pixels"].append({"pixel": f"r{row}c15", "scan_anchor_y_mm": anchor,
                                             "samples": samples, "fit": fit, "measurement": measurement})
                    write_json(directory / "qc.json", report)
                    anchor = round(center - 1.3, 9)
                    print(f"[QC] r{row}c15 centered at {center:.6f} mm", flush=True)
            finally:
                session.disable_qc_pixels()
        report["complete"] = True
    except BaseException as exc:
        report["error"] = repr(exc)
        raise
    finally:
        report["wall_seconds"] = time.monotonic() - start
        write_json(directory / "qc.json", report)
    return report
