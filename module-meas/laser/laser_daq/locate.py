"""Find the lit column-15 pixel: Y/Z raster, one pixel enabled at a time."""

from dataclasses import asdict
import json
import math
from pathlib import Path
import time

import numpy as np

from .config import Point
from .output import write_json
from .session import HardwareSession

ROWS = tuple(range(16))
# ETL LGAD pitch; matches the measured 1.3 mm row spacing in docs/laser_yz.md.
PIXEL_PITCH_MM = 1.3
DEFAULT_STEP_MM = PIXEL_PITCH_MM / 2  # at least two samples across every pixel
CENTER_STEP_MM = .1
MAX_EXTENSIONS = 2  # centering sweeps may grow to +/- 3 pixel pitches
CHECKPOINT_SECONDS = 30.


def stepped_axis(start, stop, step):
    """start, start+step, ... <= stop, plus stop itself so the far edge is covered."""
    if not all(math.isfinite(v) for v in (start, stop, step)) or step <= 0 or stop < start:
        raise ValueError("Require finite start <= stop and positive step")
    count = math.floor((stop - start) / step + 1e-9)
    if count > 10000:
        raise ValueError("Too many axis steps")
    axis = [round(start + i * step, 9) for i in range(count + 1)]
    if stop - axis[-1] > 1e-9:
        axis.append(round(stop, 9))
    return axis


def raster(y_min, y_max, z_start, z_stop, step):
    """Z outer (slow lab jack), Y snaking so consecutive positions stay adjacent."""
    y = stepped_axis(y_min, y_max, step)
    z = stepped_axis(z_start, z_stop, step)
    return y, z, [(yy, zz) for i, zz in enumerate(z) for yy in (y if i % 2 == 0 else y[::-1])]


def half_max_center(samples):
    """Midpoint of the contiguous >= half-peak region around the peak.

    Edges are interpolated between samples; a region reaching the first or last
    sample is unbracketed and its edge is that sample.
    """
    coords = [s["coord_mm"] for s in samples]
    rates = [s["rate_hz"] for s in samples]
    peak = max(range(len(rates)), key=rates.__getitem__)
    half = rates[peak] / 2
    lo = hi = peak
    while lo > 0 and rates[lo - 1] >= half:
        lo -= 1
    while hi < len(rates) - 1 and rates[hi + 1] >= half:
        hi += 1

    def edge(inside, outside):
        if outside is None:
            return coords[inside]
        fraction = (rates[inside] - half) / (rates[inside] - rates[outside])
        return coords[inside] + fraction * (coords[outside] - coords[inside])

    low_edge = edge(lo, lo - 1 if lo > 0 else None)
    high_edge = edge(hi, hi + 1 if hi < len(rates) - 1 else None)
    return {"center_mm": round((low_edge + high_edge) / 2, 6), "low_edge_mm": low_edge,
            "high_edge_mm": high_edge, "width_mm": high_edge - low_edge,
            "peak_rate_hz": rates[peak], "peak_mm": coords[peak],
            "low_bracketed": lo > 0, "high_bracketed": hi < len(rates) - 1,
            "bracketed": 0 < lo and hi < len(rates) - 1}


def validate_locate(settings, rows, y_min, y_max, z_start, z_stop, step, tune,
                    probe_seconds, min_counts):
    if settings.col != 15:
        raise ValueError("Pixel location scans column 15 only")
    if not rows or len(set(rows)) != len(rows) or any(row not in ROWS for row in rows):
        raise ValueError("Rows must be distinct values in 0..15")
    if not math.isfinite(probe_seconds) or not 0 < probe_seconds <= 10:
        raise ValueError("probe-seconds must be in (0, 10]")
    if min_counts < 1:
        raise ValueError("min-counts must be positive")
    args = settings.reference_args()
    for row in rows:
        if not 0 <= args._applied_dac_map[row][15] < 1023:
            raise ValueError(f"Active DAC invalid for r{row}c15")
    y, z, positions = raster(y_min, y_max, z_start, z_stop, step)
    for yy, zz in positions[:1] + positions[-1:] + [(y[0], z[0]), (y[-1], z[-1])]:
        Point(yy, tune, zz)  # Y and Z travel limits, TUNE format
    return y, z, positions


def summarize(points, rows, min_counts):
    """Per-pixel lit positions, peak rate and count-weighted centroid."""
    pixels = {}
    for row in rows:
        lit = [(p, p["counts"][str(row)], p["rates_hz"][str(row)]) for p in points
               if p["counts"].get(str(row), 0) >= min_counts]
        if not lit:
            continue
        peak, count, rate = max(lit, key=lambda item: item[2])
        weights = np.array([item[1] for item in lit], dtype=float)
        pixels[f"r{row}c15"] = {
            "lit_positions": len(lit), "peak_rate_hz": rate, "peak_count": count,
            "peak_y_mm": peak["y_mm"], "peak_z_mm": peak["z_mm"],
            "centroid_y_mm": float(np.average([item[0]["y_mm"] for item in lit], weights=weights)),
            "centroid_z_mm": float(np.average([item[0]["z_mm"] for item in lit], weights=weights))}
    best = max(pixels.items(), key=lambda item: item[1]["peak_rate_hz"], default=None)
    return {"pixels": pixels, "best_pixel": best[0] if best else None,
            "best": best[1] if best else None}


def plot_locate(directory):
    """Maximum rate over pixels, and which pixel gave it, on the Y/Z grid."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    directory = Path(directory)
    report = json.loads((directory / "locate.json").read_text())
    y, z = np.array(report["y_mm"]), np.array(report["z_mm"])
    rate = np.full((len(z), len(y)), np.nan)
    pixel = np.full((len(z), len(y)), np.nan)
    yi = {v: i for i, v in enumerate(report["y_mm"])}
    zi = {v: i for i, v in enumerate(report["z_mm"])}
    for point in report["points"]:
        if point["y_mm"] not in yi or point["z_mm"] not in zi:
            continue  # e.g. a --center-at start position off the raster grid
        rates = {int(row): value for row, value in point["rates_hz"].items()}
        counts = {int(row): value for row, value in point["counts"].items()}
        if not rates:  # prefilter found no signal at this position
            rate[zi[point["z_mm"]], yi[point["y_mm"]]] = point.get("prefilter_rate_hz", 0.)
            continue
        row = max(rates, key=rates.get)
        rate[zi[point["z_mm"]], yi[point["y_mm"]]] = rates[row]
        if counts[row] >= report["min_counts"]:
            pixel[zi[point["z_mm"]], yi[point["y_mm"]]] = row
    fig, axes = plt.subplots(1, 2, figsize=(14, 5.5), constrained_layout=True)
    mesh = axes[0].pcolormesh(y, z, np.ma.masked_invalid(rate), shading="nearest", cmap="viridis")
    fig.colorbar(mesh, ax=axes[0], label="Max self-trigger rate over pixels (Hz)")
    mesh = axes[1].pcolormesh(y, z, np.ma.masked_invalid(pixel), shading="nearest",
                              cmap="tab20", vmin=-.5, vmax=15.5)
    fig.colorbar(mesh, ax=axes[1], label="Brightest column-15 row", ticks=range(16))
    best = report["summary"]["best"]
    centered = report.get("center")
    for ax, title in zip(axes, ("Max rate", f"Lit pixel (>= {report['min_counts']} counts)")):
        ax.set(xlabel="Y position (mm)", ylabel="Z travel from compressed home (mm)", title=title)
        if best:
            ax.scatter(best["peak_y_mm"], best["peak_z_mm"], marker="*", s=200,
                       color="red", edgecolor="white", zorder=3, label="Brightest raster point")
        if centered and "center_y_mm" in centered:
            ax.scatter(centered["center_y_mm"], centered["center_z_mm"], marker="X", s=150,
                       color="cyan", edgecolor="black", zorder=4,
                       label=f"{centered['pixel']} half-max center")
        if best or centered:
            ax.legend(loc="upper right", fontsize=8)
    status = (" (stopped at first lit pixel)" if report.get("stopped_early")
              else "" if report["complete"] else " (incomplete)")
    fig.suptitle("Column-15 pixel location" + status
                 + (f": best {report['summary']['best_pixel']}" if best else ": no lit pixel"))
    fig.savefig(directory / "locate.png", dpi=160)
    plt.close(fig)
    if centered and "center_y_mm" in centered:
        fig, axes = plt.subplots(1, 2, figsize=(12, 4.5), constrained_layout=True)
        for ax, key, label in zip(axes, ("y_scan", "z_scan"), ("Y position (mm)", "Z travel (mm)")):
            scan = centered[key]
            ax.plot([s["coord_mm"] for s in scan["samples"]], [s["rate_hz"] for s in scan["samples"]],
                    marker=".", color="tab:blue")
            ax.axhline(scan["peak_rate_hz"] / 2, color="gray", linestyle=":", label="Half max")
            for edge in (scan["low_edge_mm"], scan["high_edge_mm"]):
                ax.axvline(edge, color="gray", linestyle="--")
            ax.axvline(scan["center_mm"], color="red", label=f"Center {scan['center_mm']:.3f} mm")
            ax.set(xlabel=label, ylabel="Self-trigger rate (Hz)", title=f"{centered['pixel']} "
                   + key[0].upper() + " sweep" + ("" if scan["bracketed"] else " (unbracketed)"))
            ax.legend(fontsize=8)
        fig.savefig(directory / "locate_center.png", dpi=160)
        plt.close(fig)


def run_locate(settings, directory, *, rows=ROWS, y_min, y_max, z_start=0., z_stop=10.,
               step=DEFAULT_STEP_MM, tune=90., probe_seconds=.2, min_counts=20,
               prefilter=False, stop_when_found=True, center_step=CENTER_STEP_MM,
               resume=False, center_at=None, session_factory=HardwareSession, plotter=plot_locate):
    rows = tuple(rows)
    y, z, positions = validate_locate(settings, rows, y_min, y_max, z_start, z_stop, step,
                                      tune, probe_seconds, min_counts)
    if not math.isfinite(center_step) or not 0 < center_step <= PIXEL_PITCH_MM / 2:
        raise ValueError("center-step must be in (0, 0.65] mm")
    if center_at is not None:
        center_at = tuple(map(float, center_at))
        Point(center_at[0], tune, center_at[1])
        if resume or not (y_min <= center_at[0] <= y_max and z_start <= center_at[1] <= z_stop):
            raise ValueError("--center-at must lie within the Y/Z limits and cannot be resumed")
    directory = Path(directory).resolve()
    plan = {"settings": asdict(settings), "rows": list(rows), "col": 15, "y_mm": y, "z_mm": z,
            "step_mm": step, "tune": tune, "probe_seconds": probe_seconds,
            "min_counts": min_counts, "prefilter": prefilter,
            "stop_when_found": stop_when_found, "center_step_mm": center_step}
    if center_at is not None:
        plan["center_at"] = list(center_at)
    if resume:
        report = json.loads((directory / "locate.json").read_text())
        report.setdefault("center_step_mm", CENTER_STEP_MM)  # reports before this field used it
        # The grid may grow or shrink (e.g. a higher Z stop) if it keeps every measured position.
        changed = sorted(key for key, value in plan.items()
                         if key not in ("y_mm", "z_mm") and report.get(key) != value)
        if changed:
            raise ValueError("Resume needs the same settings; changed: " + ", ".join(changed))
        planned = set(positions)
        dropped = [(p["y_mm"], p["z_mm"]) for p in report["points"]
                   if (p["y_mm"], p["z_mm"]) not in planned]
        if dropped:
            raise ValueError(f"Resume grid changed: {len(dropped)} measured positions are not in "
                             f"the new grid, e.g. Y={dropped[0][0]} Z={dropped[0][1]}")
        if (report["y_mm"], report["z_mm"]) != (y, z):
            report.setdefault("grid_changes", []).append(
                {"from": {"y_mm": report["y_mm"], "z_mm": report["z_mm"]}, "to": {"y_mm": y, "z_mm": z}})
            report["y_mm"], report["z_mm"] = y, z
        if report["complete"]:
            raise ValueError("This locate scan already finished; nothing to resume")
        report.pop("error", None)
        report["resumes"] = report.get("resumes", 0) + 1
    else:
        directory.mkdir(parents=True, exist_ok=False)
        report = {"schema_version": 1, "complete": False, **plan,
                  "metric": "EVENT_CNT self-triggers; FIFO data discarded unread", "points": []}
    done = {(point["y_mm"], point["z_mm"]) for point in report["points"]}
    if done:
        print(f"[LOCATE] Resuming: {len(done)}/{len(positions)} positions already measured", flush=True)
    write_json(directory / "locate.json", report)
    prior_seconds = report.get("wall_seconds", 0.)
    start = last_checkpoint = time.monotonic()
    selected = None  # selection writes take 0.3 s per row; skip unchanged ones

    def select(chosen):
        nonlocal selected
        if selected != chosen:
            selected = None  # unknown if the write fails part way
            session.select_qc_pixels(chosen)
            selected = chosen

    def probe(yy, zz):
        state = session.prepare(Point(yy, tune, zz), directory)
        count, seconds = session.count_triggers(probe_seconds)
        return state, count, count / seconds

    def line(row, axis, fixed, center):
        """Half-max center along one axis with only `row` enabled.

        Starts at +/- one pixel pitch. A side whose falling edge is not reached is
        extended by another pitch, at most MAX_EXTENSIONS times, within the limits.
        """
        low, high = (y_min, y_max) if axis == "y" else (z_start, z_stop)
        select((row,))
        pitch = round(PIXEL_PITCH_MM / center_step)
        samples = {}

        def coord(k):
            return round(center + k * center_step, 9)

        def inside(k):
            return low - 1e-9 <= coord(k) <= high + 1e-9

        def sweep(ks):
            for k in ks:
                if coord(k) in samples or not inside(k):
                    continue
                yy, zz = (coord(k), fixed) if axis == "y" else (fixed, coord(k))
                state, count, rate = probe(yy, zz)
                samples[coord(k)] = {"coord_mm": coord(k), "y_readback_mm": state["position_mm"],
                                     "z_readback_mm": state["z_mm"], "count": count, "rate_hz": rate}

        k_low, k_high = -pitch, pitch
        sweep(range(k_low, k_high + 1))
        for extension in range(MAX_EXTENSIONS + 1):
            fit = half_max_center([samples[c] for c in sorted(samples)])
            grow_low = not fit["low_bracketed"] and inside(k_low - 1)
            grow_high = not fit["high_bracketed"] and inside(k_high + 1)
            if extension == MAX_EXTENSIONS or not (grow_low or grow_high):
                break
            if grow_low:  # outward from the current edge
                sweep(range(k_low - 1, k_low - pitch - 1, -1))
                k_low -= pitch
            if grow_high:
                sweep(range(k_high + 1, k_high + pitch + 1))
                k_high += pitch
        print(f"[LOCATE] r{row}c15 {axis.upper()} center {fit['center_mm']:.3f} mm, half-max edges "
              f"{fit['low_edge_mm']:.3f}..{fit['high_edge_mm']:.3f} mm"
              + ("" if fit["bracketed"] else " (unbracketed)"), flush=True)
        return {"samples": [samples[c] for c in sorted(samples)], "extensions": extension, **fit}

    def center(row, yy, zz):
        """Y sweep at the hit's Z, then Z sweep at the Y center; finish on the center."""
        result = {"pixel": f"r{row}c15", "start_y_mm": yy, "start_z_mm": zz}
        result["y_scan"] = line(row, "y", zz, yy)
        cy = min(max(result["y_scan"]["center_mm"], y_min), y_max)
        result["z_scan"] = line(row, "z", cy, zz)
        cz = min(max(result["z_scan"]["center_mm"], z_start), z_stop)
        state, count, rate = probe(cy, cz)
        result.update(center_y_mm=cy, center_z_mm=cz, y_readback_mm=state["position_mm"],
                      z_readback_mm=state["z_mm"], confirm_count=count, confirm_rate_hz=rate,
                      confirmed=count >= min_counts,
                      bracketed=result["y_scan"]["bracketed"] and result["z_scan"]["bracketed"])
        print(f"[LOCATE] Centered on r{row}c15 at Y={cy:.3f} Z={cz:.3f} mm: {count} counts "
              f"({rate:.0f} Hz)" + ("" if result["confirmed"] else " -- NOT confirmed"), flush=True)
        return result

    def measure(index, yy, zz, total):
        """Probe the requested rows at one position, one pixel enabled at a time."""
        state = session.prepare(Point(yy, tune, zz), directory)
        point = {"y_mm": yy, "z_mm": zz, "y_readback_mm": state["position_mm"],
                 "z_readback_mm": state["z_mm"], "counts": {}, "rates_hz": {}}
        probe_rows = rows
        if prefilter:
            select(rows)
            count, seconds = session.count_triggers(probe_seconds)
            point["prefilter_count"], point["prefilter_rate_hz"] = count, count / seconds
            if count < min_counts:
                probe_rows = ()
        # Alternate row order so each position reuses the last selection.
        for row in (probe_rows if index % 2 == 0 else probe_rows[::-1]):
            select((row,))
            count, seconds = session.count_triggers(probe_seconds)
            point["counts"][str(row)] = count
            point["rates_hz"][str(row)] = count / seconds
        report["points"].append(point)
        lit = {r: c for r, c in point["counts"].items() if c >= min_counts}
        print(f"[LOCATE] {index + 1}/{total} Y={yy:.3f} Z={zz:.3f} "
              + (", ".join(f"r{r}c15={c}" for r, c in lit.items()) or "no signal"), flush=True)
        return point, lit

    try:
        with session_factory(settings) as session:
            try:
                if center_at is not None:
                    point, lit = measure(0, *center_at, 1)
                    if not lit:
                        raise ValueError(f"No lit column-15 pixel at --center-at Y={center_at[0]} "
                                         f"Z={center_at[1]}")
                    row = int(max(lit, key=lambda r: point["rates_hz"][r]))
                    report["center"] = center(row, *center_at)
                    report["stopped_early"] = True
                for index, (yy, zz) in enumerate(positions if center_at is None else ()):
                    if (yy, zz) in done:
                        continue
                    point, lit = measure(index, yy, zz, len(positions))
                    if lit and stop_when_found:
                        row = int(max(lit, key=lambda r: point["rates_hz"][r]))
                        report["center"] = center(row, yy, zz)
                        report["stopped_early"] = True
                        break
                    if time.monotonic() - last_checkpoint > CHECKPOINT_SECONDS:
                        report["summary"] = summarize(report["points"], rows, min_counts)
                        write_json(directory / "locate.json", report)
                        last_checkpoint = time.monotonic()
            finally:
                session.disable_qc_pixels()
        report["complete"] = True
    except BaseException as exc:
        report["error"] = repr(exc)
        raise
    finally:
        report["summary"] = summarize(report["points"], rows, min_counts)
        report["wall_seconds"] = prior_seconds + time.monotonic() - start
        write_json(directory / "locate.json", report)
        try:
            plotter(directory)
        except Exception as exc:  # never mask an acquisition error with a plot error
            print(f"[LOCATE] Plot failed: {exc!r}", flush=True)
    return report
