"""Column-15 row-by-row Y scans with quadratic mean-TOT centers (reuses QC pieces)."""

from contextlib import nullcontext
from dataclasses import asdict, replace
import json
import math
from pathlib import Path
import time

import numpy as np

from motion_safety import safe_position_mm
from .config import Point
from .locate import PIXEL_PITCH_MM
from .output import write_json
from .qc import fit_center, point_stats, scan_positions
from .scan import run_scan
from .session import HardwareSession

MIN_PROBE_COUNTS = 20  # 0.2 s trigger count treated as signal before a 20k-event acquisition
LOW_RATE_SECONDS = 5.  # edge points too slow for the event target within half the timeout


def validate_rows(settings, rows, first_center, z, y_min, y_max, tune, direction):
    if settings.col != 15:
        raise ValueError("Row scans use column 15 only")
    if not rows or len(set(rows)) != len(rows) or any(r not in range(16) for r in rows):
        raise ValueError("Rows must be distinct values in 0..15")
    if direction not in (1, -1):
        raise ValueError("direction must be +1 or -1")
    safe_position_mm(y_min)
    safe_position_mm(y_max)
    Point(first_center, tune, z)
    args = settings.reference_args()
    for row in rows:
        if not 0 <= args._applied_dac_map[row][15] < 1023:
            raise ValueError(f"Active DAC invalid for r{row}c15")
    # Nominal plan: every guessed window must fit inside the cable-clear interval.
    for i in range(len(rows)):
        for position in scan_positions(round(first_center + direction * i * PIXEL_PITCH_MM, 9)):
            Point(position, tune, z)
            if not y_min <= position <= y_max:
                raise ValueError(f"Nominal r{rows[i]}c15 window reaches Y={position}, outside "
                                 f"[{y_min}, {y_max}]")


def plot_rows(directory):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    directory = Path(directory)
    report = json.loads((directory / "rows.json").read_text())
    pixels = report["pixels"]
    colors = plt.cm.viridis(np.linspace(0, .95, max(len(pixels), 1)))
    fig, ax = plt.subplots(figsize=(13, 5.5), constrained_layout=True)
    grid, axes = plt.subplots(4, 4, figsize=(15, 12), constrained_layout=True)
    for pixel, color, panel in zip(pixels, colors, axes.flat):
        samples = [s for s in pixel["samples"] if s["mean_tot"] is not None]
        y = [s["y_mm"] for s in samples]
        tot = [s["mean_tot"] for s in samples]
        for target in (ax, panel):
            target.plot(y, tot, "o", ms=3, color=color, label=pixel["pixel"] if target is ax else None)
        fit = pixel.get("fit")
        if fit:
            a, b, c = fit["coefficients_a_b_c"]
            x = np.linspace(fit["origin_y_mm"] - .5, fit["origin_y_mm"] + .5, 50)
            curve = np.polyval([a, b, c], x - fit["origin_y_mm"])
            for target in (ax, panel):
                target.plot(x, curve, "-", color="red" if target is panel else color, lw=1.2)
            panel.axvline(fit["center_y_mm"], color="red", ls="--", lw=.8)
            panel.set_title(f"{pixel['pixel']}: {fit['center_y_mm']:.3f} mm (R² {fit['r_squared']:.2f})", fontsize=9)
        else:
            panel.set_title(f"{pixel['pixel']}: {pixel.get('error', 'no fit')}"[:60], fontsize=8, color="red")
        panel.set(xlabel="Y (mm)", ylabel="Mean TOT")
    for panel in list(axes.flat)[len(pixels):]:
        panel.axis("off")
    ax.set(xlabel="Y position (mm)", ylabel="Mean TOT (code)",
           title=f"Column-15 rows, Z = {report['z_mm']} mm, TUNE {report['tune']}% "
                 f"({report['max_events']} events/point; lines: quadratic fits)"
                 + ("" if report["complete"] else " (incomplete)"))
    ax.legend(fontsize=7, loc="upper left", bbox_to_anchor=(1.01, 1.0))
    ax.grid(alpha=.3)
    fig.savefig(directory / "rows_mean_tot.png", dpi=160)
    grid.suptitle("Mean TOT per pixel with quadratic fit (red) and center (dashed)")
    grid.savefig(directory / "rows_mean_tot_grid.png", dpi=140)
    plt.close(fig)
    plt.close(grid)
    pitch = report.get("pitch_fit")
    if pitch:
        fig, ax = plt.subplots(figsize=(7, 4.5), constrained_layout=True)
        rows = [p["row"] for p in pixels if p.get("fit")]
        centers = [p["fit"]["center_y_mm"] for p in pixels if p.get("fit")]
        ax.plot(rows, centers, "o")
        x = np.array([min(rows), max(rows)])
        ax.plot(x, pitch["slope_mm_per_row"] * x + pitch["intercept_mm"], "-",
                label=f"{pitch['slope_mm_per_row']:.4f} mm/row, RMS {pitch['residual_rms_mm'] * 1000:.0f} µm")
        ax.set(xlabel="Row (column 15)", ylabel="Fitted center Y (mm)", title="Row centers")
        ax.legend()
        ax.grid(alpha=.3)
        fig.savefig(directory / "rows_centers.png", dpi=160)
        plt.close(fig)


def run_row_scan(settings, directory, *, rows=tuple(range(16)), first_center, z, tune, y_min, y_max,
                 direction=1, max_events=20000, probe_seconds=.2, session_factory=HardwareSession,
                 scan_runner=run_scan, stats_reader=point_stats, plotter=plot_rows):
    """Scan each row's +/-1 mm window (0.1 mm steps) in Y at fixed Z; fit mean TOT.

    The first window is centered on `first_center`; each later window on the previous
    fitted center (or previous guess, if that fit failed) plus `direction` * 1.3 mm.
    Positions are first checked with short trigger counts; only lit positions get the
    event-target acquisition, so a dark point cannot hang on the target.
    """
    rows = tuple(rows)
    validate_rows(settings, rows, first_center, z, y_min, y_max, tune, direction)
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=False)
    report = {"schema_version": 1, "complete": False, "settings": asdict(settings), "rows": list(rows),
              "col": 15, "first_center_y_mm": first_center, "z_mm": z, "tune": tune,
              "direction": direction, "pitch_guess_mm": PIXEL_PITCH_MM, "max_events": max_events,
              "y_limits_mm": [y_min, y_max], "probe_seconds": probe_seconds,
              "metric": "mean TOT code, CAL (160,200), TOT (0,300), both pulses", "pixels": []}
    write_json(directory / "rows.json", report)
    start = time.monotonic()
    current = replace(settings, max_events=max_events, duration=None)
    try:
        with session_factory(settings) as session:
            try:
                anchor = first_center
                for row in rows:
                    positions = scan_positions(anchor)
                    for position in positions:
                        if not y_min <= position <= y_max:
                            raise ValueError(f"r{row}c15 window reaches Y={position}, outside the limits")
                    pixel = {"pixel": f"r{row}c15", "row": row, "anchor_y_mm": anchor, "samples": []}
                    report["pixels"].append(pixel)
                    session.select_qc_pixels([row])
                    probes = {}
                    for position in positions:
                        session.prepare(Point(position, tune, z), directory)
                        probes[position] = session.count_triggers(probe_seconds)[0]
                    pixel["probe_counts"] = {str(p): probes[p] for p in positions}
                    # Event target only where the probed rate reaches it within half the timeout.
                    fast_counts = max_events / (settings.timeout / 2) * probe_seconds
                    fast = [p for p in positions if probes[p] >= fast_counts]
                    slow = [p for p in positions if MIN_PROBE_COUNTS <= probes[p] < fast_counts]
                    measured = {}
                    for name, chosen, mode in (("scan", fast, replace(current, row=row)),
                                               ("scan_low_rate", slow, replace(current, row=row, max_events=None,
                                                                               duration=LOW_RATE_SECONDS))):
                        if chosen:
                            manifest = scan_runner(mode, [Point(p, tune, z) for p in chosen],
                                                   directory / f"r{row}c15_{name}", analysis=False,
                                                   session_factory=lambda _: nullcontext(session))
                            for item in manifest["points"]:  # keyed by requested Y
                                measured[item["position_mm"]] = {**item, "mode": "events" if mode.max_events
                                                                 else f"{LOW_RATE_SECONDS:g} s"}
                    lit = fast + slow
                    for position in positions:
                        item = measured.get(position)
                        if item is None:
                            pixel["samples"].append({"y_mm": position, "requested_y_mm": position,
                                                     "probe_count": probes[position], "hits": 0,
                                                     "mean_tot": None})
                            continue
                        pixel["samples"].append({"y_mm": item["state"]["position_mm"], "requested_y_mm": position,
                                                 "probe_count": probes[position], "directory": item["directory"],
                                                 "mode": item["mode"],
                                                 "quality_flagged": item.get("quality_flagged"),
                                                 **stats_reader(item["directory"], row)})
                    try:
                        pixel["fit"] = fit_center(pixel["samples"])
                        anchor = round(pixel["fit"]["center_y_mm"] + direction * PIXEL_PITCH_MM, 9)
                        print(f"[ROWS] r{row}c15 center {pixel['fit']['center_y_mm']:.4f} mm "
                              f"(R² {pixel['fit']['r_squared']:.3f})", flush=True)
                    except ValueError as exc:  # keep going; the next guess uses the nominal pitch
                        pixel["error"] = str(exc)
                        anchor = round(anchor + direction * PIXEL_PITCH_MM, 9)
                        print(f"[ROWS] r{row}c15 fit failed: {exc}; {len(lit)}/{len(positions)} lit",
                              flush=True)
                    write_json(directory / "rows.json", report)
            finally:
                session.disable_qc_pixels()
        report["complete"] = True
    except BaseException as exc:
        report["error"] = repr(exc)
        raise
    finally:
        fitted = [(p["row"], p["fit"]["center_y_mm"]) for p in report["pixels"] if p.get("fit")]
        if len(fitted) >= 3:
            r, c = np.array(fitted).T
            slope, intercept = np.polyfit(r, c, 1)
            residual = c - (slope * r + intercept)
            report["pitch_fit"] = {"slope_mm_per_row": float(slope), "intercept_mm": float(intercept),
                                   "residual_rms_mm": float(np.sqrt(np.mean(residual ** 2))),
                                   "rows_fitted": len(fitted)}
        report["wall_seconds"] = time.monotonic() - start
        write_json(directory / "rows.json", report)
        try:
            plotter(directory)
        except Exception as exc:
            print(f"[ROWS] Plot failed: {exc!r}", flush=True)
    return report
