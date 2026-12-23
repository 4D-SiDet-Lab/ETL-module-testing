"""MIP-matched (mean TOT 100) timing resolution at each column-15 pixel's spot.

The spot comes from a `yz` scan (apex Y, Z on the fitted tilt line), a `rows`
Y scan (fitted Y center, the scan's single Z), or fixed 1.3 mm steps from a
given r0c15 Y at one Z. Columns 14 and 13
of the same row are measured from that same spot: only the selected pixel's
threshold/trigger path changes. X is never commanded.
"""

from contextlib import nullcontext
from dataclasses import asdict, replace
import csv
import json
import math
from pathlib import Path
import time

import numpy as np

from laser_homing import AXIS_CHANNELS
from motion_safety import safe_position_mm
from .analysis import AnalysisPool, analyze
from .config import Point
from .locate import PIXEL_PITCH_MM
from .output import write_json
from .scan import run_scan
from .session import SELECTABLE_COLUMNS, HardwareSession

TARGET_TOT = 100.
TOT_TOLERANCE = 2.5  # 0.1% TUNE is ~1.7 TOT on the steep c15 slope; repeats differ by ~1 TOT
MIN_HITS = 100  # accepted hits for a usable mean TOT, as in the QC/rows fits
MIN_PROBE_COUNTS = 20  # 0.2 s trigger count treated as signal (dark counts are 0)
FIT_HALF_WIDTH = .6  # % TUNE around the interpolated crossing used by the linear fit
DIAGNOSTIC_STEP = 10.  # % TUNE spacing of the extra points drawn for an unreachable pixel
SUMMARY_DIR = "double_pulse_plots_l1diff0_FIX_current_setup"
METRIC = "mean TOT code, CAL (160,200), TOT (0,300), both pulses"
RESOLUTION = "fine delta-TOA clipped-core sigma / sqrt(2) (pixel_sigma_ps when present)"


def tilt_positions(path, rows, z_source="line"):
    """Per-row laser spot from a `yz` diagnostics file: apex Y, Z on the apex Z-vs-Y line."""
    report = json.loads(Path(path).read_text())
    line = report.get("apex_z_vs_y")
    if not line:
        raise ValueError(f"No apex Z-vs-Y tilt line in {path}")
    fits = {f["row"]: f for f in report.get("local_peak_fits", []) if f.get("complete")}
    missing = [row for row in rows if row not in fits]
    if missing:
        raise ValueError(f"No fitted apex for rows {missing} in {path}")
    positions = {}
    for row in rows:
        y = fits[row]["y_mm"]
        z_line = line["slope"] * (y - line["mean_x"]) + line["intercept_at_mean_x"]
        positions[row] = {"y_mm": round(y, 6), "z_mm": round(z_line if z_source == "line" else fits[row]["z_mm"], 6),
                          "apex_z_mm": fits[row]["z_mm"], "line_z_mm": z_line}
    tilt = {"kind": "yz", "source": str(Path(path).resolve()), "z_source": z_source, "slope_dz_dy": line["slope"],
            "slope_standard_error": line.get("slope_standard_error"), "angle_deg": line.get("angle_deg"),
            "mean_y_mm": line["mean_x"], "z_at_mean_y_mm": line["intercept_at_mean_x"]}
    return positions, tilt


def rows_positions(path, rows, z=None):
    """Per-row laser spot from a `rows` Y scan: fitted Y center, one Z for every row.

    Z is the rows scan's own Z unless `z` overrides it. No tilt is applied.
    """
    report = json.loads(Path(path).read_text())
    fits = {p["row"]: p["fit"] for p in report.get("pixels", []) if p.get("fit")}
    missing = [row for row in rows if row not in fits]
    if missing:
        raise ValueError(f"No fitted Y center for rows {missing} in {path}; "
                         f"fitted rows: {sorted(fits)} (limit with --rows)")
    if report.get("col", 15) != 15:
        raise ValueError(f"{path} is not a column-15 rows scan")
    z_mm = report["z_mm"] if z is None else z
    positions = {row: {"y_mm": round(fits[row]["center_y_mm"], 6), "z_mm": round(z_mm, 6),
                       "fit_r_squared": fits[row].get("r_squared")} for row in rows}
    source = {"kind": "rows", "source": str(Path(path).resolve()), "z_mm": z_mm,
              "rows_scan_z_mm": report["z_mm"], "z_overridden": z is not None,
              "pitch_fit": report.get("pitch_fit")}
    return positions, source


def pitch_positions(r0_y, z, rows, pitch=PIXEL_PITCH_MM, direction=1):
    """Per-row laser spot by fixed steps from r0c15: Y = r0_y + direction * row * pitch, one Z.

    The step counts from row 0, not from the first row scanned, so `--rows 4 5`
    still lands on r4/r5. Nothing is measured; it assumes the nominal pitch.
    """
    if direction not in (1, -1):
        raise ValueError("direction must be +1 or -1")
    if not (math.isfinite(pitch) and pitch > 0):
        raise ValueError("pitch must be positive")
    if z is None:
        raise ValueError("--r0-y needs --z (the Z for every row)")
    positions = {row: {"y_mm": round(r0_y + direction * row * pitch, 6), "z_mm": round(z, 6)}
                 for row in rows}
    source = {"kind": "pitch", "r0_y_mm": r0_y, "z_mm": z, "pitch_mm": pitch, "direction": direction}
    return positions, source


def validate_mip(settings, positions, rows, cols, y_min, y_max, tune_guess, *, target, tolerance,
                 coarse, fine, search_seconds, low_rate_seconds, max_confirm):
    if settings.stage_channel != AXIS_CHANNELS["y"]:
        raise ValueError("MIP scans move only Y (channel 1); X (channel 2) is never commanded")
    if settings.col != 15:
        raise ValueError("The laser spot is set on column 15")
    if not rows or len(set(rows)) != len(rows) or any(r not in range(16) for r in rows):
        raise ValueError("Rows must be distinct values in 0..15")
    if not cols or len(set(cols)) != len(cols) or any(c not in SELECTABLE_COLUMNS for c in cols):
        raise ValueError(f"Columns must be distinct values in {SELECTABLE_COLUMNS}")
    safe_position_mm(y_min)
    safe_position_mm(y_max)
    args = settings.reference_args()
    for row in rows:
        spot = positions[row]
        Point(spot["y_mm"], tune_guess, spot["z_mm"])
        if not y_min <= spot["y_mm"] <= y_max:
            raise ValueError(f"r{row}c15 spot Y={spot['y_mm']} outside [{y_min}, {y_max}]")
        for col in cols:
            if not 0 <= args._applied_dac_map[row][col] < 1023:
                raise ValueError(f"Active DAC invalid for r{row}c{col}")
    if not (math.isfinite(target) and target > 0 and math.isfinite(tolerance) and tolerance > 0):
        raise ValueError("Target TOT and tolerance must be positive")
    if not 0 < fine <= coarse <= 100 or not math.isclose(coarse / fine, round(coarse / fine)):
        raise ValueError("Require 0 < fine step <= coarse step, with coarse a multiple of fine")
    for name, seconds in (("search", search_seconds), ("low-rate", low_rate_seconds)):
        if not math.isfinite(seconds) or not 0 < seconds <= settings.timeout:
            raise ValueError(f"{name} duration must be positive and at most the timeout")
    if max_confirm < 1:
        raise ValueError("At least one confirming acquisition is required")


def mip_stats(directory, row, col):
    """Selected-pixel mean TOT with the existing CAL/TOT cuts, plus its spread."""
    import awkward as ak
    import uproot

    with uproot.open(Path(directory) / "events.root", handler=uproot.source.file.MemmapSource) as root:
        data = root["Events"].arrays(["row", "col", "tot_code", "cal_code"])
    selected = ((data.row == row) & (data.col == col) & (data.cal_code > 160)
                & (data.cal_code < 200) & (data.tot_code > 0) & (data.tot_code < 300))
    tot = ak.to_numpy(ak.flatten(data.tot_code[selected]))
    result = {"hits": len(tot), "mean_tot": float(tot.mean()) if len(tot) else None}
    if len(tot) > 1:
        result.update(tot_std=float(tot.std(ddof=1)), mean_tot_err=float(tot.std(ddof=1) / math.sqrt(len(tot))))
    return result


def usable_tot(sample):
    if sample.get("mean_tot") is None or sample.get("hits", 0) < MIN_HITS:
        return None
    return sample["mean_tot"]


def find_mip_tune(measure, start, *, target=TARGET_TOT, coarse=2., fine=.2, floor_after=3,
                  fit_half_width=FIT_HALF_WIDTH):
    """Bracket mean TOT = target on a coarse TUNE grid, then sample the bracket finely.

    TUNE attenuates: mean TOT falls as TUNE rises. `measure(tune)` returns a sample
    with "hits"/"mean_tot"; dark or sparse samples count as below the target. After
    `floor_after` coarse steps down without a bracket, TUNE 0 (full intensity) is
    checked so an unreachable pixel does not walk the whole range.
    """
    samples = {}
    stage = "start"

    def tot(tune):
        tune = round(min(max(tune, 0.), 100.), 1)
        if tune not in samples:
            samples[tune] = {"tune": tune, "stage": stage, **measure(tune)}
        value = usable_tot(samples[tune])
        return tune, (-math.inf if value is None else value)

    tune, value = tot(start)
    stage = "coarse"
    lo = hi = None
    status = "bracketed"
    if value >= target:
        while lo is None and tune < 100:
            above = tune
            tune, value = tot(tune + coarse)
            if value < target:
                lo, hi = above, tune
        if lo is None:
            status = "above_target_at_tune_100"
    else:
        steps = 0
        while lo is None and tune > 0:
            if steps == floor_after:
                stage = "floor"
                if tot(0.)[1] < target:
                    break
                stage = "coarse"
            below = tune
            tune, value = tot(tune - coarse)
            steps += 1
            if value >= target:
                lo, hi = tune, below
        if lo is None:
            status = "unreachable"
            if usable_tot(samples[0.]) is not None:  # draw the attainable curve
                stage = "diagnostic"
                for k in range(1, int(start // DIAGNOSTIC_STEP) + 1):
                    tot(k * DIAGNOSTIC_STEP)
    result = {"status": status, "start_tune": round(start, 1), "target_tot": target,
              "coarse_step": coarse, "fine_step": fine}
    if status != "bracketed":
        result["boundary_tune"] = 0. if status == "unreachable" else 100.
        result["samples"] = list(samples.values())
        return result
    stage = "fine"
    for k in range(1, round((hi - lo) / fine)):
        tot(lo + k * fine)
    valid = sorted((t, usable_tot(s)) for t, s in samples.items() if usable_tot(s) is not None)
    inside = [(t, v) for t, v in valid if lo - 1e-9 <= t <= hi + 1e-9]
    interpolated = None
    for (t1, v1), (t2, v2) in zip(inside, inside[1:]):
        if v1 >= target > v2:
            interpolated = t1 + (v1 - target) * (t2 - t1) / (v1 - v2)
            break
    if interpolated is None:  # the low end is above target by construction; a dark interior breaks it
        interpolated = lo
    near = [(t, v) for t, v in valid if abs(t - interpolated) <= fit_half_width + 1e-9]
    fit = None
    if len(near) >= 3:
        x, y = np.array(near).T
        slope, intercept = np.polyfit(x, y, 1)
        if slope < 0:
            residual = y - (slope * x + intercept)
            fit = {"slope_tot_per_percent": float(slope), "intercept": float(intercept), "n": len(near),
                   "tune_range": [float(x.min()), float(x.max())],
                   "residual_rms_tot": float(np.sqrt(np.mean(residual ** 2))),
                   "tune": float((target - intercept) / slope)}
    chosen = fit["tune"] if fit and lo <= fit["tune"] <= hi else interpolated
    bracket_values = dict(inside)
    slope = (fit["slope_tot_per_percent"] if fit else
             (bracket_values.get(hi, target) - bracket_values[lo]) / (hi - lo))
    result.update(bracket=[lo, hi], interpolated_tune=interpolated, fit=fit,
                  slope_tot_per_percent=slope if slope < 0 else None,
                  mip_tune=round(min(max(chosen, lo), hi), 1), samples=list(samples.values()))
    return result


def tolerant_analyze(directory, row, col):
    """Low-statistics pixels (column 13) may have no timing pairs: record, do not abort."""
    try:
        return analyze(directory, row, col)
    except Exception as exc:  # analysis_job.json already holds the command and error
        return {"complete": False, "error": repr(exc)}


def read_resolution(directory):
    """Pixel resolution with the existing convention: fine delta-TOA sigma / sqrt(2)."""
    directory = Path(directory)
    summaries = sorted((directory / SUMMARY_DIR).glob("summary_l1diff0_dbcid*.json"))
    if not summaries:
        try:
            job = json.loads((directory / "analysis_job.json").read_text())
        except (OSError, ValueError):
            return {"error": "No analysis summary"}
        return {"error": job.get("error") or "No analysis summary"}
    summary = json.loads(summaries[0].read_text())
    fit = summary.get("fine_delta_toa_fit")
    if not fit:
        return {"error": "No fine delta-TOA fit", "summary": str(summaries[0]), "n_pairs": summary.get("n_pairs")}
    if "pixel_sigma_ps" in fit:
        sigma, error = float(fit["pixel_sigma_ps"]), float(fit["pixel_sigma_err_ps"])
    else:
        sigma, error = fit["sigma_ps"] / math.sqrt(2), fit["sigma_err_ps"] / math.sqrt(2)
    tot = summary.get("tot_per_pulse", {})
    return {"pixel_resolution_ps": sigma, "pixel_resolution_err_ps": error,
            "pair_sigma_ps": fit["sigma_ps"], "n_pairs": summary.get("n_pairs"),
            "pair_tot1_mean": tot.get("pulse1", {}).get("mean"),
            "pair_tot2_mean": tot.get("pulse2", {}).get("mean"), "summary": str(summaries[0])}


def run_mip(settings, directory, *, positions, tilt=None, spot_source=None, rows=tuple(range(16)), cols=(15, 14, 13),
            tune_guess=96.4, y_min, y_max, target=TARGET_TOT, tolerance=TOT_TOLERANCE, coarse=2.,
            fine=.2, floor_after=3, search_seconds=2., low_rate_seconds=60., probe_seconds=.2,
            max_confirm=3, analysis=True, session_factory=HardwareSession, scan_runner=run_scan,
            stats_reader=mip_stats, analyzer=tolerant_analyze, resolution_reader=read_resolution,
            plotter=None):
    """For each row: move once to the column-15 spot, then find each column's MIP TUNE.

    Search points are short timed acquisitions (no timing analysis). The chosen TUNE
    is confirmed with an event-target acquisition (a timed one at low rate); if its
    mean TOT misses the target by more than `tolerance`, TUNE is corrected along the
    measured slope, at most `max_confirm` acquisitions. The attempt closest to the
    target is analyzed for resolution in the background while the next pixel runs.
    """
    rows, cols = tuple(rows), tuple(cols)
    validate_mip(settings, positions, rows, cols, y_min, y_max, tune_guess, target=target,
                 tolerance=tolerance, coarse=coarse, fine=fine, search_seconds=search_seconds,
                 low_rate_seconds=low_rate_seconds, max_confirm=max_confirm)
    plotter = plot_mip if plotter is None else plotter
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=False)
    report = {"schema_version": 1, "complete": False, "settings": asdict(settings), "rows": list(rows),
              "cols": list(cols), "tilt": tilt, "spot_source": spot_source or tilt, "positions": {f"r{r}c15": positions[r] for r in rows},
              "target_tot": target, "tot_tolerance": tolerance, "metric": METRIC, "resolution": RESOLUTION,
              "search": {"tune_guess": tune_guess, "coarse_step": coarse, "fine_step": fine,
                         "floor_after": floor_after, "search_seconds": search_seconds,
                         "probe_seconds": probe_seconds, "min_hits": MIN_HITS,
                         "fit_half_width": FIT_HALF_WIDTH},
              "final": {"max_events": settings.max_events, "duration": settings.duration,
                        "low_rate_seconds": low_rate_seconds, "max_confirm": max_confirm},
              "y_limits_mm": [y_min, y_max], "pixels": []}
    write_json(directory / "mip_resolution.json", report)
    start_time = time.monotonic()
    jobs = AnalysisPool(enabled=analysis, worker=analyzer)
    error = None
    try:
        with session_factory(settings) as session:
            session.require_axes_homed()
            reader = getattr(session, "x_readback", None)
            if reader is not None:
                report["x_readback_mm"] = [{"when": "start", "time_unix": time.time(), "x_mm": reader()}]
            try:
                last = {}  # column -> previous row's MIP TUNE, the next start guess
                for row in rows:
                    y, z = positions[row]["y_mm"], positions[row]["z_mm"]
                    this_row = {}
                    for col in cols:
                        session.select_qc_pixels([row], col)
                        pixel = {"pixel": f"r{row}c{col}", "row": row, "col": col,
                                 "laser_spot": f"r{row}c15", "requested_y_mm": y, "requested_z_mm": z}
                        report["pixels"].append(pixel)
                        counter = [0]

                        def acquire(tune, name, *, final=False, row=row, col=col):
                            jobs.check()
                            session.prepare(Point(y, tune, z), directory)
                            count, seconds = session.count_triggers(probe_seconds)
                            sample = {"tune": tune, "probe_count": count,
                                      "probe_rate_hz": count / seconds if seconds else None}
                            if count < MIN_PROBE_COUNTS:
                                return {**sample, "mode": "dark", "hits": 0, "mean_tot": None}
                            if not final:
                                mode = replace(settings, max_events=None, duration=search_seconds)
                            elif settings.max_events is None:
                                mode = settings
                            elif count >= settings.max_events / (settings.timeout / 2) * probe_seconds:
                                mode = settings
                            else:  # too slow for the event target within half the timeout
                                mode = replace(settings, max_events=None, duration=low_rate_seconds)
                            target_dir = directory / f"r{row}c{col}" / f"{counter[0]:03d}_{name}_tune{tune:g}"
                            counter[0] += 1
                            manifest = scan_runner(replace(mode, row=row, col=col), [Point(y, tune, z)], target_dir,
                                                   analysis=False, session_factory=lambda _: nullcontext(session),
                                                   check_external=jobs.check)
                            item = manifest["points"][0]
                            state = item["state"]
                            return {**sample, "mode": (f"{mode.max_events} events" if mode.max_events
                                                       else f"{mode.duration:g} s"),
                                    "directory": item["directory"], "y_mm": state["position_mm"],
                                    "z_mm": state.get("z_mm"), "quality_flagged": item.get("quality_flagged"),
                                    **{key: state[key] for key in ("time_unix", "laser_tune_readback",
                                                                    "laser_head_temp_c") if key in state},
                                    **stats_reader(item["directory"], row, col)}

                        def search_sample(tune):
                            sample = acquire(tune, "search")
                            pixel.setdefault("search_samples", []).append({"tune": tune, **sample})
                            write_json(directory / "mip_resolution.json", report)
                            return sample

                        start = next((value for value in (last.get(col), this_row.get(col + 1),
                                                          this_row.get(col + 2)) if value is not None),
                                     tune_guess)
                        search = find_mip_tune(search_sample, start, target=target, coarse=coarse,
                                               fine=fine, floor_after=floor_after)
                        pixel.pop("search_samples", None)
                        pixel["search"] = search
                        bracketed = search["status"] == "bracketed"
                        tune = search["mip_tune"] if bracketed else search["boundary_tune"]
                        attempts = pixel["attempts"] = []
                        for _ in range(max_confirm if bracketed else 1):
                            sample = acquire(tune, "final", final=True)
                            attempts.append(sample)
                            write_json(directory / "mip_resolution.json", report)
                            value = usable_tot(sample)
                            if value is None or abs(value - target) <= tolerance or not search.get("slope_tot_per_percent"):
                                break
                            corrected = round(min(max(tune + (target - value) / search["slope_tot_per_percent"],
                                                      0.), 100.), 1)
                            if corrected in [a["tune"] for a in attempts]:
                                break
                            tune = corrected
                        measured = [a for a in attempts if usable_tot(a) is not None]
                        final = min(measured, key=lambda a: abs(a["mean_tot"] - target)) if measured else None
                        pixel["final"] = final
                        # Matched means the confirmed 20k-event TOT is in the band, even at the TUNE 0
                        # boundary where the short search runs fell just short of bracketing it.
                        pixel["mip_matched"] = bool(final and abs(final["mean_tot"] - target) <= tolerance)
                        if bracketed:
                            last[col] = this_row[col] = final["tune"] if final else search["mip_tune"]
                        if final is not None:
                            jobs.submit(final["directory"], row, col)
                        write_json(directory / "mip_resolution.json", report)
                        print(f"[MIP] r{row}c{col}: {search['status']}, TUNE "
                              f"{final['tune'] if final else tune:g}, mean TOT "
                              f"{final['mean_tot'] if final else float('nan'):.1f}", flush=True)
                if reader is not None:
                    report["x_readback_mm"].append({"when": "end", "time_unix": time.time(), "x_mm": reader()})
                    report["x_unchanged"] = abs(report["x_readback_mm"][-1]["x_mm"]
                                                - report["x_readback_mm"][0]["x_mm"]) < 1e-6
            finally:
                session.disable_qc_pixels()
    except BaseException as exc:
        error = exc
    finally:
        try:
            jobs.close()
        except BaseException as exc:
            if error is None:
                error = exc
            else:
                error.add_note("Background analysis: " + repr(exc))
        for pixel in report["pixels"]:
            if analysis and pixel.get("final"):
                pixel["resolution"] = resolution_reader(pixel["final"]["directory"])
        report["complete"] = error is None
        if error is not None:
            report["error"] = repr(error)
        report["wall_seconds"] = time.monotonic() - start_time
        write_json(directory / "mip_resolution.json", report)
        try:
            plotter(directory)
        except Exception as exc:
            report.setdefault("plot_errors", []).append(repr(exc))
            write_json(directory / "mip_resolution.json", report)
    if error is not None:
        raise error
    return report


def pixel_matrices(report):
    """16x16 [row][col] maps (NaN where not measured) of resolution, mean TOT and TUNE."""
    maps = {name: np.full((16, 16), np.nan) for name in ("resolution", "resolution_err", "tot", "tune")}
    matched = np.zeros((16, 16), bool)
    measured = np.zeros((16, 16), bool)
    for pixel in report["pixels"]:
        row, col, final = pixel["row"], pixel["col"], pixel.get("final")
        if not final:
            continue
        measured[row, col] = True
        matched[row, col] = pixel.get("mip_matched", False)
        maps["tot"][row, col] = final["mean_tot"]
        maps["tune"][row, col] = final["tune"]
        resolution = pixel.get("resolution") or {}
        if "pixel_resolution_ps" in resolution:
            maps["resolution"][row, col] = resolution["pixel_resolution_ps"]
            maps["resolution_err"][row, col] = resolution["pixel_resolution_err_ps"]
    return maps, matched, measured


def pixel_map(values, colored, path, *, label, title, module, fmt, note=None):
    """Threshold/noise-width style 16x16 matshow (ts_parser.plot_threshold)."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.patches import Rectangle
    try:
        import mplhep as hep
        style = hep.style.CMS
    except ImportError:
        style = {}

    with plt.style.context(style):
        fig, ax = plt.subplots(1, 1, figsize=(15, 15))
        shown = np.where(colored, values, np.nan)
        finite = shown[np.isfinite(shown)]
        cax = ax.matshow(shown, vmin=finite.min() if finite.size else None,
                         vmax=finite.max() if finite.size else None)
        ax.xaxis.tick_bottom()
        ax.set_xticks(range(16))
        ax.set_yticks(range(16))
        ax.set_xlabel("Column")
        ax.set_ylabel("Row")
        fig.colorbar(cax, ax=ax, shrink=0.8, label=label)
        for row in range(16):
            for col in range(16):
                value = values[row, col]
                if not np.isfinite(value):
                    continue
                if colored[row, col]:
                    rgba = cax.cmap(cax.norm(value))
                    luminance = .299 * rgba[0] + .587 * rgba[1] + .114 * rgba[2]
                    ax.text(col, row, fmt.format(value), ha="center", va="center", fontsize="xx-small",
                            color="k" if luminance > .5 else "w")
                else:  # measured, but not at the MIP target
                    ax.add_patch(Rectangle((col - .5, row - .5), 1, 1, facecolor="0.85", edgecolor="0.4",
                                           hatch="///", lw=.5))
                    ax.text(col, row, f"({fmt.format(value)})", ha="center", va="center",
                            fontsize="xx-small", color="k")
        ax.text(0.0, 1.005, "CMS", fontsize=32, color='black', horizontalalignment='left',
                verticalalignment='bottom', transform=ax.transAxes, fontweight='bold')
        ax.text(0.12, 1.01, "ETL Preliminary", fontsize=24, color='black', horizontalalignment='left',
                verticalalignment='bottom', transform=ax.transAxes, fontstyle='italic')
        ax.text(1.0, 1.01, f"Module {module}", fontsize=24, color='black', horizontalalignment='right',
                verticalalignment='bottom', transform=ax.transAxes)
        ax.text(0.0, -0.06, title + (f"\n{note}" if note else ""), fontsize=16, transform=ax.transAxes,
                va="top")
        fig.savefig(path, bbox_inches="tight")
        plt.close(fig)


def plot_tune_scan(ax, pixel, target, tolerance, zoom):
    search = pixel["search"]
    styles = {"start": ("D", "tab:purple"), "coarse": ("o", "tab:blue"), "floor": ("s", "tab:red"),
              "fine": (".", "tab:green"), "diagnostic": ("^", "tab:gray")}
    for stage, (marker, color) in styles.items():
        chosen = [s for s in search["samples"] if s["stage"] == stage]
        good = [s for s in chosen if usable_tot(s) is not None]
        dark = [s for s in chosen if usable_tot(s) is None]
        if good:
            ax.errorbar([s["tune"] for s in good], [s["mean_tot"] for s in good],
                        yerr=[s.get("mean_tot_err", 0) for s in good], fmt=marker, color=color, ms=4,
                        label=stage)
        if dark:
            ax.plot([s["tune"] for s in dark], [0] * len(dark), "x", color=color, ms=5,
                    label=f"{stage} (no signal)")
    ax.axhspan(target - tolerance, target + tolerance, color="tab:orange", alpha=.15)
    ax.axhline(target, color="tab:orange", lw=1)
    fit = search.get("fit")
    if fit:
        x = np.array(fit["tune_range"])
        ax.plot(x, fit["slope_tot_per_percent"] * x + fit["intercept"], "-", color="tab:red", lw=1.2,
                label=f"fit {fit['slope_tot_per_percent']:.1f} TOT/%")
    for i, attempt in enumerate(pixel.get("attempts", [])):
        if usable_tot(attempt) is not None:
            ax.errorbar(attempt["tune"], attempt["mean_tot"], yerr=attempt.get("mean_tot_err", 0), fmt="*",
                        ms=12, color="k" if attempt == pixel.get("final") else "0.6", zorder=5,
                        label=f"confirm {i + 1} ({attempt['mode']})")
    final = pixel.get("final")
    if final:
        ax.axvline(final["tune"], color="k", ls="--", lw=.8)
    if zoom and search["status"] == "bracketed":
        center = final["tune"] if final else search["mip_tune"]
        lo, hi = search["bracket"]
        ax.set_xlim(min(lo, center - 1) - .2, max(hi, center + 1) + .2)
        ax.set_ylim(target - 40, target + 40)
    ax.set(xlabel="TUNE (%)", ylabel="Mean TOT (code)")
    ax.grid(alpha=.3)
    if search["status"] == "bracketed":
        title = (f"{pixel['pixel']}: TUNE {final['tune']:g}, TOT {final['mean_tot']:.1f}" if final
                 else f"{pixel['pixel']}: TUNE {search['mip_tune']:g} (no confirmation)")
        color = "k" if pixel.get("mip_matched") else "tab:red"
    elif pixel.get("mip_matched"):
        title = f"{pixel['pixel']}: TUNE {final['tune']:g} (limit), TOT {final['mean_tot']:.1f}"
        color = "k"
    else:
        best = max([usable_tot(s) or 0 for s in search["samples"]] + [usable_tot(final or {}) or 0])
        title = f"{pixel['pixel']}: TOT {target:g} not reached (max {best:.1f})"
        color = "tab:red"
    ax.set_title(title, fontsize=9, color=color)


def plot_mip(directory):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    directory = Path(directory)
    report = json.loads((directory / "mip_resolution.json").read_text())
    target, tolerance = report["target_tot"], report["tot_tolerance"]
    module = report["settings"]["moduleid"]
    pixels = [p for p in report["pixels"] if p.get("search")]
    incomplete = "" if report["complete"] else " (incomplete)"
    maps, matched, _ = pixel_matrices(report)
    note = f"hatched: mean TOT {target:g} ± {tolerance:g} not reached (value at the closest TUNE)"
    pixel_map(maps["resolution"], matched, directory / "resolution_map.png",
              label=r"Pixel timing resolution $\sigma_{\Delta t}/\sqrt{2}$ [ps]", module=module, fmt="{:.1f}",
              title=f"Pixel timing resolution at mean TOT {target:g}{incomplete}", note=note)
    pixel_map(maps["tot"], matched, directory / "tot_map.png", label="Mean TOT (code)",
              module=module, fmt="{:.1f}", title=f"Mean TOT at the MIP TUNE ({report['metric']}){incomplete}",
              note=note)
    pixel_map(maps["tune"], matched, directory / "tune_map.png", label="Laser TUNE (%)", module=module,
              fmt="{:.1f}", title=f"Laser TUNE giving mean TOT {target:g}{incomplete}", note=note)

    scans = directory / "tune_scans"
    scans.mkdir(exist_ok=True)
    for pixel in pixels:
        fig, axes = plt.subplots(1, 2, figsize=(13, 5), constrained_layout=True)
        plot_tune_scan(axes[0], pixel, target, tolerance, zoom=False)
        plot_tune_scan(axes[1], pixel, target, tolerance, zoom=True)
        axes[1].legend(fontsize=7, loc="upper right")
        fig.suptitle(f"{pixel['pixel']} TUNE search, laser at {pixel['laser_spot']} "
                     f"(Y {pixel['requested_y_mm']:.3f}, Z {pixel['requested_z_mm']:.3f} mm)")
        fig.savefig(scans / f"tune_scan_{pixel['pixel']}.png", dpi=130)
        plt.close(fig)
    for col in report["cols"]:
        chosen = [p for p in pixels if p["col"] == col]
        if not chosen:
            continue
        fig, axes = plt.subplots(4, 4, figsize=(17, 14), constrained_layout=True)
        for pixel, ax in zip(sorted(chosen, key=lambda p: p["row"]), axes.flat):
            plot_tune_scan(ax, pixel, target, tolerance, zoom=True)
        for ax in list(axes.flat)[len(chosen):]:
            ax.axis("off")
        fig.suptitle(f"Column {col}: mean TOT vs TUNE (stars: confirming acquisitions, dashed: chosen TUNE, "
                     f"band: {target:g} ± {tolerance:g}){incomplete}")
        fig.savefig(directory / f"tune_scans_c{col}.png", dpi=120)
        plt.close(fig)

    fig, axes = plt.subplots(1, 3, figsize=(17, 5), constrained_layout=True)
    for col in report["cols"]:
        rows = [r for r in range(16) if matched[r, col]]
        if rows:
            axes[0].plot(rows, maps["tune"][rows, col], "o-", label=f"c{col}")
            axes[1].plot(rows, maps["tot"][rows, col], "o-", label=f"c{col}")
            good = [r for r in rows if np.isfinite(maps["resolution"][r, col])]
            axes[2].errorbar(good, maps["resolution"][good, col], yerr=maps["resolution_err"][good, col],
                             fmt="o-", label=f"c{col}")
    axes[1].axhspan(target - tolerance, target + tolerance, color="tab:orange", alpha=.15)
    for ax, ylabel in zip(axes, ("MIP TUNE (%)", "Mean TOT (code)",
                                 r"Pixel resolution $\sigma_{\Delta t}/\sqrt{2}$ [ps]")):
        ax.set(xlabel="Row", ylabel=ylabel)
        ax.grid(alpha=.3)
        ax.legend()
    fig.suptitle(f"MIP-matched pixels (mean TOT {target:g} ± {tolerance:g}){incomplete}")
    fig.savefig(directory / "mip_summary.png", dpi=140)
    plt.close(fig)

    with (directory / "mip_resolution.csv").open("w", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["pixel", "row", "col", "status", "mip_matched", "tune", "mean_tot", "mean_tot_err",
                         "hits", "pixel_resolution_ps", "pixel_resolution_err_ps", "n_pairs", "directory"])
        for pixel in pixels:
            final = pixel.get("final") or {}
            resolution = pixel.get("resolution") or {}
            writer.writerow([pixel["pixel"], pixel["row"], pixel["col"], pixel["search"]["status"],
                             pixel.get("mip_matched"), final.get("tune"), final.get("mean_tot"),
                             final.get("mean_tot_err"), final.get("hits"), resolution.get("pixel_resolution_ps"),
                             resolution.get("pixel_resolution_err_ps"), resolution.get("n_pairs"),
                             final.get("directory")])
