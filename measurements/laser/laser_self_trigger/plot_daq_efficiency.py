#!/usr/bin/env python3
"""Compare nominal pulse capture, selected-pair yield, and readout retention.

The Siglent emits one double-pulse pair per configured repetition period.
Use measured trigger_seconds, rather than requested duration or total wall time.
Nominal input counts are estimates, without an independent generator counter.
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

from plot_pulse_timing import RUNS


def load_efficiencies(root):
    records = []
    for period_us, run, source in RUNS:
        points = list((root / run).glob("point_*_tune90_*"))
        if len(points) != 1:
            raise ValueError(f"Expected one tune 90 point in {root / run}")
        point_dir = points[0]
        summary_path = point_dir / "summary.json"
        summary = json.loads(summary_path.read_text())
        result = summary["result"]
        analysis_path = (point_dir / "double_pulse_plots_l1diff0_FIX_current_setup"
                         / "summary_l1diff0_dbcid5.json")
        analysis = json.loads(analysis_path.read_text())
        point = json.loads((point_dir / "point.json").read_text())
        if (summary["settings"]["row"], summary["settings"]["col"], point["tune"]) != (3, 15, 90):
            raise ValueError(f"Expected r3c15 at tune 90 in {point_dir}")
        seconds = result["trigger_seconds"]
        hardware_events = (result["final_status"]["event_cnt"]
                           - result["start_status"]["event_cnt"]) % 2**32
        if not result["complete"] or not math.isfinite(seconds) or seconds <= 0 or hardware_events <= 0:
            raise ValueError(f"Invalid acquisition in {summary_path}")
        expected_pairs = seconds * 1e6 / period_us
        expected_pulses = 2 * expected_pairs
        saved_events = result["writer"]["records"]
        raw_hits = result["totals"]["selected_pixel_hits"]
        selected_pairs = analysis["n_pairs"]
        records.append(dict(
            period_us=period_us, run=run, source=source, laser_tune=point["tune"],
            trigger_seconds=seconds, requested_duration_seconds=summary["settings"]["duration"],
            pulses_per_period=2, nominal_expected_pairs=expected_pairs,
            nominal_expected_pulses=expected_pulses, nominal_pulse_rate_hz=2e6 / period_us,
            hardware_events=hardware_events, saved_events=saved_events,
            raw_target_hits=raw_hits, selected_hits=analysis["n_selected_hits"],
            selected_pairs=selected_pairs, raw_target_hit_rate_hz=raw_hits / seconds,
            selected_pair_rate_hz=selected_pairs / seconds,
            nominal_pulse_capture_pct=100 * raw_hits / expected_pulses,
            nominal_selected_pair_yield_pct=100 * selected_pairs / expected_pairs,
            saved_event_retention_pct=100 * saved_events / hardware_events,
            selected_hits_per_raw_hit_pct=100 * analysis["n_selected_hits"] / raw_hits,
            paired_hits_per_raw_hit_pct=100 * 2 * selected_pairs / raw_hits,
            acquisition_quality_flagged=result["quality_flagged"],
            bad_chunk_count=len(result["bad_chunks"]), lost_words_delta=result["lost_words_delta"],
            acquisition_summary_path=str(summary_path.resolve()),
            analysis_summary_path=str(analysis_path.resolve()),
        ))
    return pd.DataFrame(records).sort_values("period_us")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scan-root", type=Path,
                        default=Path(__file__).resolve().parent / "outputs" / "Sep28")
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    points = load_efficiencies(args.scan_root)
    output_dir = args.output_dir or args.scan_root / "comparison_Siglent_pulse_timing"
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = output_dir / "PulsePeriod_vs_DAQ_Efficiency_tune90"
    points.to_csv(stem.with_suffix(".csv"), index=False)
    x = points["period_us"].to_numpy()
    fig, axes = plt.subplots(1, 3, figsize=(16, 5), layout="constrained")
    rate_ax, capture_ax, retention_ax = axes
    rate_ax.plot(x, points["nominal_pulse_rate_hz"].to_numpy(), "--", color="0.4",
                 label="Nominal pulses: 2 / period")
    rate_ax.plot(x, points["raw_target_hit_rate_hz"].to_numpy(), "o-", color="#2878b5",
                 label="Recorded target hits")
    rate_ax.set_yscale("log")
    rate_ax.set_ylabel("Rate during trigger interval [Hz]")
    rate_ax.set_title("Input and recorded rates")
    rate_ax.legend(fontsize=9)
    capture_ax.plot(x, points["nominal_pulse_capture_pct"].to_numpy(), "o-", color="#2878b5",
                    label="Raw target hits / nominal pulses")
    capture_ax.plot(x, points["nominal_selected_pair_yield_pct"].to_numpy(), "s-", color="#d97924",
                    label="Selected pairs / nominal pairs")
    capture_ax.set_ylabel("Capture or selected-pair yield [%]")
    capture_ax.set_title("Efficiency relative to nominal input")
    capture_ax.set_ylim(40, 52)
    capture_ax.legend(fontsize=8, loc="lower left")
    retention_ax.plot(x, points["saved_event_retention_pct"].to_numpy(), "o-", color="#2878b5")
    retention_ax.set_ylabel("Saved ROOT events / hardware EVENT_CNT [%]")
    retention_ax.set_title("Readout retention after hardware count")
    retention_ax.set_ylim(99.5, 100.08)
    retention_ax.axhline(100, color="0.5", linestyle="--", linewidth=1)
    for ax in axes:
        ax.set_xscale("log")
        ax.xaxis.set_major_locator(FixedLocator(x))
        ax.xaxis.set_major_formatter(FixedFormatter(["50", "100", "200", "500", "1000", "4000"]))
        ax.xaxis.set_minor_locator(NullLocator())
        ax.set_xlabel("Pulse-pair repetition period [µs]")
        ax.tick_params(axis="x", labelsize=9)
        ax.grid(True, linestyle="--", alpha=0.25)
        ax.spines[["top", "right"]].set_visible(False)
        ax.margins(x=0.08)
    fig.suptitle("Siglent SDG2122X · r3c15 · tune 90 · 125 ns pair gap · 4 ms from tune scan\n"
                 "Nominal input = 2 pulses per period × measured trigger interval; no independent input counter",
                 fontsize=11)
    for extension in (".png", ".pdf"):
        fig.savefig(stem.with_suffix(extension), dpi=200)
        print(f"Saved {stem.with_suffix(extension)}")
    plt.close(fig)
    print(points[["period_us", "trigger_seconds", "raw_target_hit_rate_hz", "nominal_pulse_capture_pct",
                  "nominal_selected_pair_yield_pct", "saved_event_retention_pct"]].to_string(index=False))
    print(f"Saved {stem.with_suffix('.csv')}")


if __name__ == "__main__":
    main()
