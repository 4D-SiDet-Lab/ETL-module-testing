"""Compare per-row quadratic TOT maxima with 1.3 mm spacing from Sep08_2."""

import argparse
import csv
import json
from pathlib import Path
import re

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np


SCANS = ("Sep08_2", "Sep10", "Sep10_2", "Sep10_3", "Sep10_4", "Sep10_5")
SUMMARY = "*/double_pulse_plots_l1diff0_FIX_current_setup/summary_l1diff0_dbcid5.json"
PITCH_MM = 1.3
FIT_HALF_WIDTH_MM = 0.5
PULSES = (("pulse1", "TOT1", "#1f77b4", "o"),
          ("pulse2", "TOT2", "#ff7f0e", "s"))


def load_scan(folder):
    records = []
    for filename in sorted(folder.glob(SUMMARY)):
        content = json.loads(filename.read_text())
        position = re.search(r"_([^_]+)mm_", filename.parent.parent.name)
        if position is None:
            raise ValueError(f"Missing position in {filename}")
        # Combined-folder names can have incorrect row labels; use metadata.
        row = int(content["selection"]["row"])
        column = int(content["selection"]["col"])
        for pulse, label, _, _ in PULSES:
            stats = content["tot_per_pulse"][pulse]
            error = stats.get("mean_err")
            if error is None:
                error = (stats["std"] / np.sqrt(stats["n"])
                         if stats["n"] > 0 else np.nan)
            records.append(dict(row=row, column=column, pulse=label,
                                x=float(position[1]), y=float(stats["mean"]),
                                error=float(error)))
    if not records:
        raise ValueError(f"No summaries in {folder}")
    return records


def fit_pulse(records, label):
    points = np.array([(r["x"], r["y"], r["error"])
                       for r in records if r["pulse"] == label])
    valid = np.isfinite(points).all(axis=1) & (points[:, 2] > 0)
    if not valid.any():
        raise ValueError(f"Insufficient valid points for {label}")
    positions = points[valid, 0]
    midpoint = (positions.min() + positions.max()) / 2
    # Include boundary points despite floating-point position names.
    valid &= np.abs(points[:, 0] - midpoint) <= FIT_HALF_WIDTH_MM + 1e-9
    x, y, error = points[valid].T
    if len(x) <= 3 or np.unique(x).size < 3:
        raise ValueError(f"Insufficient valid points for {label} within "
                         f"±{FIT_HALF_WIDTH_MM} mm of scan midpoint")
    polynomial = np.polynomial.Polynomial.fit(x, y, 2, w=1 / error)
    roots = polynomial.deriv().roots()
    if polynomial.coef[2] >= 0 or len(roots) != 1:
        raise ValueError(f"{label} quadratic does not have a maximum")
    apex = float(roots[0])
    if not np.isfinite(apex) or not x.min() <= apex <= x.max():
        raise ValueError(f"{label} maximum is outside the measured interval")
    return dict(polynomial=polynomial, apex_mm=apex,
                x_min_mm=float(x.min()), x_max_mm=float(x.max()),
                n_fit=len(x), n_excluded=int((~valid).sum()),
                chi2_ndof=float(np.sum(((y - polynomial(x)) / error) ** 2)
                                / (len(x) - 3)))


def plot_points(ax, records, label, color, marker, legend_label):
    points = np.array([(r["x"], r["y"], r["error"])
                       for r in records if r["pulse"] == label])
    valid = np.isfinite(points).all(axis=1) & (points[:, 2] >= 0)
    x, y, error = points[valid].T
    ax.errorbar(x.tolist(), y.tolist(), yerr=error.tolist(), linestyle="none",
                marker=marker, markersize=4, markerfacecolor="white",
                color=color, capsize=2, alpha=0.8, label=legend_label)


def plot_fit(ax, fit, color, label):
    x = np.linspace(fit["x_min_mm"], fit["x_max_mm"], 300)
    ax.plot(x.tolist(), fit["polynomial"](x).tolist(), "--", color=color,
            linewidth=1.8, label=label)
    ax.plot(fit["apex_mm"], float(fit["polynomial"](fit["apex_mm"])),
            "*", color=color, markersize=11, zorder=5)


def style(ax):
    ax.grid(True, linestyle="--", alpha=0.25)
    ax.spines[["top", "right"]].set_visible(False)


def save_pixel_positions(scans, moduleid, output_root):
    """Export measured Y maxima for each pixel and pulse (no pitch extrapolation)."""
    destination = output_root / str(moduleid) / "pixel_positions.json"
    content = {
        "schema_version": 1,
        "module_id": moduleid,
        "axis": "y",
        "units": "mm",
        "method": "quadratic TOT maximum",
        "fit_half_width_mm": FIT_HALF_WIDTH_MM,
        "pixels": {
            f"r{scan['row']}c{scan['column']}": {
                "row": scan["row"],
                "column": scan["column"],
                "source_scan": scan["name"],
                # The source measurement time must be supplied, never the fit/export time.
                "measured_at": scan.get("measured_at"),
                "deprecated": scan.get("measured_at") is None,
                "position_y_mm": {
                    label: scan["fits"][label]["apex_mm"]
                    for _, label, _, _ in PULSES
                },
            }
            for scan in scans
        },
    }
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(content, indent=2, allow_nan=False) + "\n")
    return destination


def main(moduleid=667):
    root = Path(__file__).resolve().parent
    output = root / "Sep10_all_pos_scans"
    combined = load_scan(output)
    scans = []
    for name in SCANS:
        records = load_scan(root / name)
        pixels = {(r["row"], r["column"]) for r in records}
        if len(pixels) != 1:
            raise ValueError(f"Expected one pixel in {name}: {pixels}")
        row, column = pixels.pop()
        fits = {label: fit_pulse(records, label) for _, label, _, _ in PULSES}
        scans.append(dict(name=name, row=row, column=column, records=records, fits=fits))
    if len({s["row"] for s in scans}) != len(scans) or len({s["column"] for s in scans}) != 1:
        raise ValueError("Scans must have distinct rows in a single column")
    reference = next(s for s in scans if s["name"] == "Sep08_2")
    scans.sort(key=lambda s: s["row"])
    table = []
    for scan in scans:
        fig, ax = plt.subplots(figsize=(11, 6), layout="constrained")
        for _, label, color, marker in PULSES:
            fit = scan["fits"][label]
            expected = reference["fits"][label]["apex_mm"] + (
                scan["row"] - reference["row"]) * PITCH_MM
            fit["expected_mm"] = expected
            fit["offset_um"] = (fit["apex_mm"] - expected) * 1000
            table.append(dict(scan=scan["name"], row=scan["row"], column=scan["column"],
                              pulse=label, **{k: v for k, v in fit.items() if k != "polynomial"}))
            plot_points(ax, scan["records"], label, color, marker, label)
            plot_fit(ax, fit, color, f"{label} apex = {fit['apex_mm']:.4f} mm")
            ax.axvline(expected, color=color, linestyle=":", alpha=0.7)
        ax.set(title=f"{scan['name']} — row {scan['row']}, column {scan['column']}",
               xlabel="Position Y [mm]", ylabel="Mean TOT code")
        style(ax)
        ax.legend(fontsize=10)
        fig.savefig(root / scan["name"] / "PositionY_vs_MeanTOT.png", dpi=200)
        plt.close(fig)

    fig, axes = plt.subplots(2, 2, figsize=(16, 11), layout="constrained")
    colors = plt.get_cmap("tab10")
    for ax, (_, label, _, marker) in zip(axes[0], PULSES):
        for scan in scans:
            fit = scan["fits"][label]
            color = colors(scan["row"] % 10)
            points = [r for r in combined if r["row"] == scan["row"]]
            plot_points(ax, points, label, color, marker, f"Row {scan['row']} ({scan['name']})")
            plot_fit(ax, fit, color, None)
            ax.axvline(fit["expected_mm"], color=color, linestyle=":", alpha=0.7)
        ax.set(title=f"{label}: combined data and separate quadratic fits",
               xlabel="Position Y [mm]", ylabel="Mean TOT code")
        ax.legend(fontsize=8, ncol=2, loc="lower center")
        style(ax)

    location_ax, offset_ax = axes[1]
    rows = [s["row"] for s in scans]
    for _, label, color, marker in PULSES:
        fits = [s["fits"][label] for s in scans]
        actual = [f["apex_mm"] for f in fits]
        expected = [f["expected_mm"] for f in fits]
        location_ax.plot(rows, actual, marker, color=color, markersize=7,
                         markerfacecolor="none", label=f"{label} fitted maximum")
        location_ax.plot(rows, expected, ":", color=color, alpha=0.7,
                         label=f"{label} expected: Sep08_2 + (row − 4) × 1.3 mm")
        for row, value in zip(rows, expected):
            location_ax.axhline(value, color=color, linestyle="--", alpha=0.25)
        offset_ax.plot(rows, [f["offset_um"] for f in fits], marker=marker,
                       color=color, markerfacecolor="none", label=label)
        for row, fit in zip(rows, fits):
            dy = 12 if label == "TOT1" else -17
            location_ax.annotate(f"{fit['apex_mm']:.4f}", (row, fit["apex_mm"]),
                                 xytext=(0, dy), textcoords="offset points",
                                 ha="center", fontsize=8, color=color)
    for scan in scans:
        fit = scan["fits"]["TOT1"]
        offset_ax.annotate(f"{fit['offset_um']:+.1f} µm", (scan["row"], fit["offset_um"]),
                           xytext=(0, 10), textcoords="offset points", ha="center", fontsize=9)
    location_ax.set(title="Fitted positions vs horizontal 1.3 mm reference levels",
                    xlabel="Pixel row", ylabel="Position Y [mm]")
    offset_ax.axhline(0, color="gray", linestyle="--")
    offset_ax.set(title="Departure from assumed spacing (labels: TOT1)",
                  xlabel="Pixel row", ylabel="Fitted − expected position [µm]")
    for ax in axes[1]:
        ax.set_xticks(rows)
        ax.margins(x=0.12, y=0.18)
        ax.legend(fontsize=8, loc="best")
        style(ax)
    #fig.suptitle("Row spacing from quadratic TOT maxima — Sep08_2 (row 4) reference\n"
    #             "Stars: fitted maxima · dotted lines: expected positions · "
    #             "central-window fits weighted by mean TOT errors", fontsize=14)
    #fig.supxlabel("Quadratics are approximate: χ²/ndof = "
    #              f"{min(r['chi2_ndof'] for r in table):.0f}–{max(r['chi2_ndof'] for r in table):.0f}. "
    #              "Each pulse uses its own reference apex; row 4 offset is zero by definition.",
    #              fontsize=10)
    fig.savefig(output / "PositionY_vs_MeanTOT.png", dpi=200)
    fig.savefig(output / "PositionY_vs_MeanTOT.pdf")
    plt.close(fig)
    with (output / "quadratic_apex_comparison.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(table[0]))
        writer.writeheader()
        writer.writerows(table)
    notes = ["# Quadratic apex comparison", "",
             "Expected position = Sep08_2 apex + (row − 4) × 1.3 mm, separately for each pulse.",
             f"Fits use finite points with positive mean TOT errors within ±{FIT_HALF_WIDTH_MM} mm "
             "of each pulse's valid scan midpoint, weighted by 1/error.",
             "Rows are read from summary selection metadata, not combined-folder names.",
             "Large chi-square values indicate model mismatch; offsets are descriptive fit estimates.", "",
             "| Scan | Row | Pulse | Fitted [mm] | Expected [mm] | Offset [µm] | χ²/ndof | Used / excluded |",
             "|---|---:|---|---:|---:|---:|---:|---:|"]
    for entry in table:
        notes.append(f"| {entry['scan']} | {entry['row']} | {entry['pulse']} | "
                     f"{entry['apex_mm']:.4f} | {entry['expected_mm']:.4f} | "
                     f"{entry['offset_um']:+.2f} | {entry['chi2_ndof']:.1f} | "
                     f"{entry['n_fit']} / {entry['n_excluded']} |")
    (output / "quadratic_apex_comparison.md").write_text("\n".join(notes) + "\n")
    print("\n".join(notes))
    print(f"Saved six individual fit plots and combined PNG/PDF, CSV, and notes in {output}")
    positions_file = save_pixel_positions(scans, moduleid, root.parent / "outputs")
    print(f"Saved pixel Y positions in {positions_file}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--moduleid", "--module-id", type=int, default=667,
                        help="Module ID for outputs/<moduleid>/pixel_positions.json (default: 667)")
    main(moduleid=parser.parse_args().moduleid)
