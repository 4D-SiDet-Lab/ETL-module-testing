#!/usr/bin/env python3
"""Plot Siglent repetition-period runs at tune 90 with the 4 ms scan reference.

Run from the repository root with .venv/bin/python laser_self_trigger/plot_pulse_timing.py.
TOT statistics and timing fits come from the existing selected-pair summaries.
"""

import argparse
import json
import math
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd
from matplotlib.ticker import FixedLocator, FixedFormatter, NullLocator


RUNS = (
    (50, "Siglent_50mus_r3c15_test1", "timing test"),
    (100, "Siglent_100mus_r3c15_test1", "timing test"),
    (200, "Siglent_200mus_r3c15_test1", "timing test"),
    (500, "Siglent_500mus_r3c15_test1", "timing test"),
    (1000, "Siglent_SDG2122X_1ms_r3c15_test1", "timing test"),
    (4000, "Siglent_SDG2122X_4ms_r3c15_tune_scan_run1", "tune scan"),
)


def load_points(root):
    records = []
    reference = None
    for period_us, run, source in RUNS:
        points = list((root / run).glob("point_*_tune90_*"))
        if len(points) != 1:
            raise ValueError(f"Expected one tune 90 point in {root / run}, found {len(points)}")
        point_dir = points[0]
        point = json.loads((point_dir / "point.json").read_text())
        summary_path = (point_dir / "double_pulse_plots_l1diff0_FIX_current_setup"
                        / "summary_l1diff0_dbcid5.json")
        summary = json.loads(summary_path.read_text())
        acquisition = json.loads((point_dir / "summary.json").read_text())
        fit = summary["fine_delta_toa_fit"]
        configuration = (summary["selection"], summary["pair_definition"],
                         summary["plot_settings"], point["tune"], point["position_mm"],
                         fit.get("method", "legacy_unbinned_core"), fit.get("n_sigma_fit", 1.4),
                         fit.get("outlier_cut_nsigma"))
        if reference is None:
            reference = configuration
        elif configuration != reference:
            raise ValueError(f"Analysis settings, tune, or position differ in {summary_path}")
        if point["tune"] != 90 or summary["selection"]["row"] != 3 or summary["selection"]["col"] != 15:
            raise ValueError(f"Expected tune 90 at r3c15 in {summary_path}")
        if "pixel_sigma_ps" in fit:
            sigma, error = fit["pixel_sigma_ps"], fit["pixel_sigma_err_ps"]
        else:
            sigma = fit["sigma_ps"] / math.sqrt(2)
            error = fit["sigma_err_ps"] / math.sqrt(2)
        record = dict(period_us=period_us, source=source, run=run,
                      laser_tune=point["tune"], position_mm=point["position_mm"],
                      pair_gap_ns=summary["pair_definition"]["pulse_gap_ns"],
                      pixel_resolution_ps=sigma, pixel_resolution_err_ps=error,
                      fit_method=fit.get("method", "legacy_unbinned_core"),
                      n_fit=fit["n_fit"], n_timing_outliers=fit.get("n_outliers", 0),
                      n_pairs=summary["n_pairs"],
                      acquisition_quality_flagged=acquisition["result"]["quality_flagged"],
                      bad_chunk_count=len(acquisition["result"]["bad_chunks"]),
                      lost_words_delta=acquisition["result"]["lost_words_delta"],
                      summary_path=str(summary_path.resolve()))
        for pulse in (1, 2):
            stats = summary["tot_per_pulse"][f"pulse{pulse}"]
            record[f"tot{pulse}_mean_code"] = stats["mean"]
            record[f"tot{pulse}_mean_err_code"] = (
                stats["mean_err"] if "mean_err" in stats else stats["std"] / math.sqrt(stats["n"]))
        for key, value in record.items():
            if key.endswith(("_ps", "_code")) and not math.isfinite(value):
                raise ValueError(f"Nonfinite {key} in {summary_path}")
        if sigma <= 0 or error < 0 or any(record[f"tot{i}_mean_err_code"] < 0 for i in (1, 2)):
            raise ValueError(f"Invalid fit or uncertainty in {summary_path}")
        records.append(record)
    return pd.DataFrame(records).sort_values("period_us")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scan-root", type=Path,
                        default=Path(__file__).resolve().parent / "outputs" / "Sep28")
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    points = load_points(args.scan_root)
    output_dir = args.output_dir or args.scan_root / "comparison_Siglent_pulse_timing"
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = output_dir / "PulsePeriod_vs_TOT_and_Resolution_tune90"
    points.to_csv(stem.with_suffix(".csv"), index=False)

    fig, (tot_ax, resolution_ax) = plt.subplots(1, 2, figsize=(12, 5), layout="constrained")
    x = points["period_us"].to_numpy()
    for pulse, color, marker in ((1, "#2878b5", "o"), (2, "#d97924", "s")):
        tot_ax.errorbar(x, points[f"tot{pulse}_mean_code"].to_numpy(),
                        yerr=points[f"tot{pulse}_mean_err_code"].to_numpy(),
                        fmt=marker + "-", color=color, capsize=4, markersize=6,
                        markerfacecolor="white", label=f"Pulse {pulse}")
    tot_ax.set_ylabel("Mean TOT [code]")
    tot_ax.set_title("Mean TOT of selected pairs")
    tot_ax.legend()
    resolution_ax.errorbar(x, points["pixel_resolution_ps"].to_numpy(),
                           yerr=points["pixel_resolution_err_ps"].to_numpy(),
                           fmt="o-", color="#2878b5", capsize=4, markersize=6,
                           markerfacecolor="white")
    resolution_ax.set_ylabel(r"Single-pixel resolution $\sigma_{\Delta t}/\sqrt{2}$ [ps]")
    resolution_ax.set_title("Timing resolution")
    resolution_ax.annotate("4 ms: tune scan", xy=(4000, points.iloc[-1]["pixel_resolution_ps"]),
                           xytext=(-8, 22), textcoords="offset points", ha="right", fontsize=9,
                           arrowprops=dict(arrowstyle="-", color="0.45"))
    for ax in (tot_ax, resolution_ax):
        ax.set_xscale("log")
        ax.xaxis.set_major_locator(FixedLocator(x))
        ax.xaxis.set_major_formatter(FixedFormatter(["50", "100", "200", "500", "1000", "4000"]))
        ax.xaxis.set_minor_locator(NullLocator())
        ax.set_xlabel("Pulse-pair repetition period [µs]")
        ax.grid(True, alpha=0.25, linestyle="--")
        ax.spines[["top", "right"]].set_visible(False)
        ax.margins(x=0.08, y=0.15)
    fig.suptitle("Siglent SDG2122X · r3c15 · laser tune 90 · pair gap 125 ns\n"
                 "Error bars: statistical mean / fit uncertainties", fontsize=12)
    for extension in (".png", ".pdf"):
        fig.savefig(stem.with_suffix(extension), dpi=200)
        print(f"Saved {stem.with_suffix(extension)}")
    plt.close(fig)
    print(points[["period_us", "tot1_mean_code", "tot2_mean_code", "pixel_resolution_ps",
                  "pixel_resolution_err_ps", "n_pairs"]].to_string(index=False))
    print(f"Saved {stem.with_suffix('.csv')}")


if __name__ == "__main__":
    main()
