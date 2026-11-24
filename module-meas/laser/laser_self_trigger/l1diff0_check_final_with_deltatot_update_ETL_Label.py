#!/usr/bin/env python3
"""
ETROC double-pulse analysis — FIX version for the current July 8 setup.

Current setup assumptions:
  - two laser pulses per double-pulse packet
  - pulse width: 12.5 ns
  - pulse separation: 50 ns
  - double-pulse packets repeat after about 2 ms

Observed/working hypothesis:
  - the two 50 ns-separated pulses are recorded with the SAME decoded L1 counter
  - therefore the real double-pulse pair should satisfy
        l1_diff == 0  and  DeltaBCID == +2
    because 50 ns / 25 ns = 2 BCID ticks.

This script intentionally uses l1_diff == 0, not l1_diff == 1.
It also writes output filenames/titles with `l1diff0_dbcid2` to avoid ambiguity.

Multi-hit events are supported.  With --require-selected-pixel, the row/column
mask is applied inside each event before flattening, so neighbouring-pixel hits
are discarded while the requested pixel is retained.

Example:
  python l1diff0_check_final.py events.root

Useful variants:
  python l1diff0_check_final.py events.root --no-analysis-cuts
  python l1diff0_check_final.py events.root --expected-bcid-window 1
"""

from pathlib import Path
import argparse
import json
import csv

import awkward as ak
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import uproot
from scipy.stats import norm
from matplotlib.colors import LogNorm
import math


# Presentation settings (font sizes are in points).
AXIS_TITLE_FONTSIZE = 16
LEGEND_FONTSIZE = 13
LASER_LABEL_FONTSIZE = 14


def add_cms_etl_header(ax, bias_voltage=None):
    """Apply the DPG presentation style and add CMS Preliminary.

    Call once after all plotting, immediately before savefig. Uses only
    Matplotlib, so each script remains usable without mplhep or helper files.
    The original helper name is retained for existing callers.
    """
    fig = ax.figure
    ax.set_xlabel(ax.get_xlabel(), fontsize=AXIS_TITLE_FONTSIZE,
                  loc="right", labelpad=6)
    ax.set_ylabel(ax.get_ylabel(), fontsize=AXIS_TITLE_FONTSIZE,
                  loc="top", labelpad=6)
    legend = ax.get_legend()
    if legend is not None:
        for text in legend.get_texts():
            text.set_fontsize(LEGEND_FONTSIZE)

    # Run conditions belong inside the axes, separate from the CMS header.
    ax.text(
        0.025, 0.965, r"Laser tests at 10$^{\circ}$C",
        transform=ax.transAxes, ha="left", va="top",
        fontsize=LASER_LABEL_FONTSIZE, fontfamily="DejaVu Sans",
        bbox=dict(facecolor="white", edgecolor="none", alpha=0.8, pad=2),
    )
    if bias_voltage is not None:
        ax.text(
            0.025, 0.89, f"HV = {bias_voltage:g} V",
            transform=ax.transAxes, ha="left", va="top",
            fontsize=LASER_LABEL_FONTSIZE, fontweight="bold",
            bbox=dict(facecolor="white", edgecolor="none", alpha=0.8, pad=2),
        )

    # Keep long existing titles inside the canvas without changing their text.
    fig.canvas.draw()
    title_width = ax.title.get_window_extent(fig.canvas.get_renderer()).width
    max_title_width = 0.95 * fig.bbox.width
    if title_width > max_title_width:
        ax.title.set_fontsize(ax.title.get_fontsize() * max_title_width / title_width)

    # Reserve a compact header row and retain the 300-dpi output size.
    fig.tight_layout(rect=(0.0, 0.0, 1.0, 0.94))
    position = ax.get_position()
    header_y = position.y1 + 0.025
    cms = fig.text(
        position.x0, header_y, "CMS", ha="left", va="baseline",
        fontsize=20, fontweight="bold", fontfamily="DejaVu Sans",
    )
    fig.canvas.draw()
    cms_width = cms.get_window_extent(fig.canvas.get_renderer()).width
    gap = 6.0 * fig.dpi / 72.0  # six points, independent of output DPI
    fig.text(
        position.x0 + (cms_width + gap) / fig.bbox.width, header_y,
        "Preliminary", ha="left", va="baseline",
        fontsize=15, fontstyle="italic", fontfamily="DejaVu Sans",
    )


def wrap_diff(diff, rollover):
    """Return signed differences after counter rollover correction."""
    diff = np.asarray(diff, dtype=np.int64)
    diff = np.where(diff > rollover // 2, diff - rollover, diff)
    diff = np.where(diff < -rollover // 2, diff + rollover, diff)
    return diff


def positive_l1_diff(l1_next, l1_prev, rollover):
    """Return forward L1 counter difference with rollover correction."""
    diff = np.asarray(l1_next, dtype=np.int64) - np.asarray(l1_prev, dtype=np.int64)
    return np.where(diff < 0, diff + rollover, diff)


def align_to_hits(values, hit_counts):
    """Return one value per hit for a branch stored per hit or once per event.

    The layout is decided from each event's entry count, not from the total
    length: one event with an extra hit and another with none give equal hit
    and event totals, and treating per-event BCID/L1 as per-hit then shifts
    them by one hit between those events (r12c13, 2026-10-30 MIP scan).
    """
    flat = ak.to_numpy(ak.flatten(values, axis=None))
    if values.ndim > 1:
        counts = ak.to_numpy(ak.num(values, axis=1))
    else:
        counts = np.ones(len(values), dtype=np.int64)
    if np.array_equal(counts, hit_counts):
        return flat, "hit-level"
    if np.all(counts == 1):
        return np.repeat(flat, hit_counts), "event-level -> repeated per hit"
    raise ValueError("entries per event match neither the hit counts nor one per event")



def finite_range(values, pad=0.5):
    values = np.asarray(values)
    values = values[np.isfinite(values)]
    if len(values) == 0:
        return -1.0, 1.0
    lo, hi = float(np.min(values)), float(np.max(values))
    if lo == hi:
        lo -= pad
        hi += pad
    return lo, hi


def safe_hist_bins(values, step=1.0, max_bins=300):
    lo, hi = finite_range(values, pad=step)
    n = int(np.ceil((hi - lo) / step)) + 1
    if n <= max_bins:
        return np.arange(np.floor(lo) - 0.5, np.ceil(hi) + 1.5, step)
    return max_bins

def unit_bins(values):
    values = np.asarray(values)
    values = values[np.isfinite(values)]

    if len(values) == 0:
        return np.arange(-0.5, 1.5, 1.0)

    lo = int(np.floor(np.min(values)))
    hi = int(np.ceil(np.max(values)))

    # integer code binning:
    # value 50 goes into [49.5, 50.5]
    # value 51 goes into [50.5, 51.5]
    return np.arange(lo - 0.5, hi + 1.5, 1.0)

def save_hist(values, bins, xlabel, ylabel, title, path, logy=False):
    values = np.asarray(values)
    values = values[np.isfinite(values)]
    if len(values) == 0:
        print(f"[WARN] Empty input for {path.name}; skipping")
        return
    plt.figure(figsize=(8, 6))
    plt.hist(values, bins=bins, alpha=0.8, edgecolor="black")
    plt.xlabel(xlabel)
    plt.ylabel(ylabel)
    #plt.title(title)
    if logy:
        plt.yscale("log")
    plt.grid(alpha=0.3)
    add_cms_etl_header(plt.gca())
    plt.savefig(path, dpi=300)
    plt.close()


def save_scatter(x, y, xlabel, ylabel, title, path):
    x = np.asarray(x)
    y = np.asarray(y)
    mask = np.isfinite(x) & np.isfinite(y)
    if np.sum(mask) == 0:
        print(f"[WARN] Empty input for {path.name}; skipping")
        return
    plt.figure(figsize=(8, 6))
    plt.scatter(x[mask], y[mask], s=8, alpha=0.35, rasterized=True)
    plt.xlabel(xlabel)
    plt.ylabel(ylabel)
    #plt.title(title)
    plt.grid(alpha=0.3)
    add_cms_etl_header(plt.gca())
    plt.savefig(path, dpi=300)
    plt.close()

def stepped_bins(values, width=1.0):
    """Return finite-value bin edges with the requested bin width."""
    values = np.asarray(values)
    values = values[np.isfinite(values)]
    if len(values) == 0:
        return np.array([-0.5, 0.5])
    if width <= 0:
        raise ValueError("Bin width must be positive")

    lo = np.floor(np.min(values) / width) * width
    hi = np.ceil(np.max(values) / width) * width
    if lo == hi:
        hi = lo + width
    return np.arange(lo, hi + width, width)


def save_hist2d_unitbins(x, y, xlabel, ylabel, title, path, logz=True,
                         x_bin_width=1.0, y_bin_width=1.0):
    x = np.asarray(x)
    y = np.asarray(y)

    mask = np.isfinite(x) & np.isfinite(y)
    if np.sum(mask) == 0:
        print(f"[WARN] Empty input for {path.name}; skipping")
        return

    x = x[mask]
    y = y[mask]

    xbins = unit_bins(x) if x_bin_width == 1 else stepped_bins(x, x_bin_width)
    ybins = unit_bins(y) if y_bin_width == 1 else stepped_bins(y, y_bin_width)

    plt.figure(figsize=(8, 6))
    if logz:
        h = plt.hist2d(x, y, bins=[xbins, ybins], norm=LogNorm())
    else:
        h = plt.hist2d(x, y, bins=[xbins, ybins])

    plt.colorbar(h[3], label="Counts")
    plt.xlabel(xlabel)
    plt.ylabel(ylabel)
    #plt.title(title)
    plt.grid(alpha=0.2)
    add_cms_etl_header(plt.gca())
    plt.savefig(path, dpi=300)
    plt.close()

def print_top_counts(name, values, max_lines=20):
    values = np.asarray(values)
    values = values[np.isfinite(values)]
    vals, counts = np.unique(values.astype(np.int64), return_counts=True)
    order = np.argsort(counts)[::-1]
    print(f"\n{name}:")
    for idx in order[:max_lines]:
        print(f"  {vals[idx]:>8}: {counts[idx]}")


def fit_core(values, n_sigma_fit=1.4):
    """Estimate the Gaussian core from events, after a robust outlier prefilter.

    Keep the existing 1.4-RMS core estimator for scan comparisons. Its sigma
    describes the clipped core, rather than an extrapolated full Gaussian.
    Extreme tails must not inflate the RMS that defines this core window.
    """
    values = np.asarray(values, dtype=np.float64)
    values = values[np.isfinite(values)]
    if len(values) < 5:
        return None

    median = np.median(values)
    rms = np.std(values)
    robust_scale = np.median(np.abs(values - median)) / norm.ppf(0.75)
    if not np.isfinite(robust_scale) or robust_scale <= 0:
        return None
    inliers = values[np.abs(values - median) <= 6.0 * robust_scale]
    if len(inliers) < 5:
        return None
    core_rms = np.std(inliers)

    if not np.isfinite(core_rms) or core_rms <= 0:
        return None
    half_window = n_sigma_fit * core_rms
    fit_values = inliers[np.abs(inliers - median) < half_window]

    if len(fit_values) < 3:
        return None

    mu, sigma = norm.fit(fit_values)
    n_fit = len(fit_values)

    mu_err = sigma / np.sqrt(n_fit)
    sigma_err = sigma / np.sqrt(2.0 * n_fit)

    return {
        "n": int(len(values)),
        "n_fit": int(n_fit),
        "median": float(median),
        "mean": float(np.mean(values)),
        "rms": float(rms),
        "method": "unbinned_clipped_core_robust_prefilter_v1",
        "robust_scale_ns": float(robust_scale),
        "outlier_cut_nsigma": 6.0,
        "n_outliers": int(len(values) - len(inliers)),
        "core_rms_ns": float(core_rms),
        "n_sigma_fit": float(n_sigma_fit),
        "fit_range_ns": [float(median - half_window), float(median + half_window)],
        "mu": float(mu),
        "sigma": float(sigma),
        "mu_err": float(mu_err),
        "sigma_err": float(sigma_err),
        "sigma_ps": float(sigma * 1000.0),
        "sigma_err_ps": float(sigma_err * 1000.0),
    }


def plot_fit_hist(values, fit, xlabel, title, path, bins=20, bias_voltage=None):
    """Plot the core estimate with only the single-pixel sigma in the legend."""
    values = np.asarray(values, dtype=np.float64)
    values = values[np.isfinite(values)]
    if len(values) == 0:
        print(f"[WARN] Empty input for {path.name}; skipping")
        return

    fig, ax = plt.subplots(figsize=(8, 6))
    display_range = None
    if fit is not None and fit["sigma"] > 0:
        half_range = max(4.0 * fit["core_rms_ns"], 5.0 * fit["sigma"])
        display_range = (fit["median"] - half_range, fit["median"] + half_range)
    counts, edges, _ = ax.hist(
        values,
        bins=bins,
        range=display_range,
        alpha=0.8,
        edgecolor="black",
        label="_nolegend_",
    )

    if fit is not None and fit["sigma"] > 0:
        bin_width = edges[1] - edges[0]
        x = np.linspace(edges[0], edges[-1], 1000)
        y = norm.pdf(x, fit["mu"], fit["sigma"]) * fit["n_fit"] * bin_width

        ax.plot(
            x,
            y,
            linewidth=2,
            label=(
                fr"Pixel $\sigma$ = {fit['sigma_ps']/math.sqrt(2):.1f} ± {fit['sigma_err_ps']/math.sqrt(2):.1f} ps"
            ),
        )
        ax.axvline(fit["mu"], linestyle="--", linewidth=1)
        #ax.axvspan(*fit["fit_range_ns"], color="orange", alpha=0.08,
        #          label="_nolegend_")
        outside = np.count_nonzero((values < edges[0]) | (values > edges[-1]))
        # Keep technical diagnostics in the log, away from presentation labels.
        print(f"[PLOT] {path.name}: {outside} pairs outside display; "
              f"robust prefilter: {fit['n_outliers']} outliers")
        ax.legend(loc="upper right", fontsize=LEGEND_FONTSIZE)

    ax.set_xlabel(xlabel)
    ax.set_ylabel("Events")
    #ax.set_title(title)
    ax.grid(alpha=0.25)
    add_cms_etl_header(ax, bias_voltage=bias_voltage)
    fig.savefig(path, dpi=300)
    plt.close(fig)


def main():
    parser = argparse.ArgumentParser(
        description="ETROC double-pulse analysis using l1_diff == 0 and DeltaBCID == expected."
    )
    parser.add_argument("input", help="Input ROOT file containing the Events tree")
    parser.add_argument("--tree", default="Events")
    parser.add_argument("--output-dir", default=None)

    parser.add_argument("--l1-rollover", type=int, default=256)
    parser.add_argument("--bcid-rollover", type=int, default=3564)
    parser.add_argument("--bcid-clock-ns", type=float, default=25.0)
    parser.add_argument("--pulse-gap-ns", type=float, default=50.0,
                        help="Current setup: two pulses are separated by 50 ns")
    parser.add_argument("--expected-bcid-window", type=int, default=0,
                        help="Default 0 means require DeltaBCID exactly equal to round(pulse_gap/25 ns)")
    parser.add_argument("--pair-l1-diff", type=int, default=0,
                        help="Current hypothesis: the two 50 ns-separated pulses have l1_diff == 0")

    parser.add_argument("--cal-lo", type=float, default=180.0)
    parser.add_argument("--cal-hi", type=float, default=200.0)
    parser.add_argument(
        "--cal-mode",
        choices=["mean", "hit"],
        default="mean",
        help=(
            "TOA-code to ns conversion: 'mean' (default) uses the mean CAL code of "
            "the selected hits of this pixel; 'hit' uses each hit's own CAL code. "
            "Per-hit CAL jitters by about one code, which adds noise to Delta-TOA and, "
            "when both pulses share a CAL code, cancels and makes the resolution look too good."
        ),
    )
    parser.add_argument("--tot-lo", type=float, default=120.0)
    parser.add_argument("--tot-hi", type=float, default=150.0)
    parser.add_argument(
        "--max-delta-tot",
        type=float,
        default=None,
        help=(
            "Optional pair-level cut requiring |TOT1 - TOT2| <= this value. "
            "Default: disabled."
        ),
    )
    parser.add_argument("--toa-lo", type=float, default=50.0)
    parser.add_argument("--toa-hi", type=float, default=650.0)
    parser.add_argument("--toa-2d-bin-width", type=float, default=20.0,
                        help="TOA-code bin width for TOT-vs-TOA plots and TOA distributions; default 20")
    parser.add_argument("--no-analysis-cuts", action="store_true")
    parser.add_argument("--require-selected-pixel", action="store_true",
                        help="If row/col branches exist, keep only the selected row/col")
    parser.add_argument("--row", type=int, default=7)
    parser.add_argument("--col", type=int, default=7)
    parser.add_argument("--toa-sign", choices=["plus", "minus"], default="plus",
                        help="plus: total_dt = DeltaBCID*25 + (toa2-toa1). minus flips the fine ToA term.")
    parser.add_argument("--nprint", type=int, default=20)
    parser.add_argument(
        "--fit-bins",
        type=int,
        default=20,
        help="Number of bins used only for timing histogram display",
    )
    parser.add_argument(
        "--daq-monitoring",
        action="store_true",
        help="Also write low-level DAQ-monitoring plots",
    )

    parser.add_argument(
        "--bias-voltage",
        type=float,
        default=None,
        help="Bias voltage for this run; shown on timing plots and stored for later BV scans",
    )
    parser.add_argument(
        "--bv-summary-csv",
        default=None,
        help="CSV file to append BV/TOT summary values",
    )

    args = parser.parse_args()

    input_path = Path(args.input).expanduser().resolve()
    outdir = Path(args.output_dir).expanduser().resolve() if args.output_dir else (
        input_path.parent / "double_pulse_plots_l1diff0_FIX_current_setup"
    )
    outdir.mkdir(parents=True, exist_ok=True)

    expected_bcid = int(round(args.pulse_gap_ns / args.bcid_clock_ns))
    expected_lo = expected_bcid - args.expected_bcid_window
    expected_hi = expected_bcid + args.expected_bcid_window
    tag = f"l1diff{args.pair_l1_diff}_dbcid{expected_bcid}"

    print(f"Opening: {input_path}")
    print(f"Saving plots to: {outdir}")
    print("Current setup assumption:")
    print(f"  pulse gap             = {args.pulse_gap_ns:.3f} ns")
    print(f"  BCID clock            = {args.bcid_clock_ns:.3f} ns")
    print(f"  expected DeltaBCID    = {expected_bcid}  accepted [{expected_lo}, {expected_hi}]")
    print(f"  required L1 diff      = {args.pair_l1_diff}")
    print(f"  TOT-vs-TOA TOA bin   = {args.toa_2d_bin_width:g} codes")

    # A file object also avoids asynchronous filesystem reads for local data.
    with input_path.open("rb") as input_stream, uproot.open(input_stream) as root_file:
        tree = root_file[args.tree]
        available = set(tree.keys())
        branches = ["event", "l1counter", "nhits", "bcid", "toa_code", "cal_code", "tot_code"]
        if "row" in available and "col" in available:
            branches += ["row", "col"]
        arrays = tree.arrays(branches, library="ak")

    all_nhits = ak.to_numpy(arrays["nhits"])
    print_top_counts("nhits distribution", all_nhits)

    has_row_col = "row" in arrays.fields and "col" in arrays.fields
    if args.require_selected_pixel and not has_row_col:
        raise RuntimeError(
            "--require-selected-pixel was requested, but row/col branches are missing."
        )

    if args.require_selected_pixel:
        # Apply the pixel selection while the arrays are still jagged.  Thus an
        # nhits==2 event containing the target and a neighbouring pixel keeps
        # only the target hit, without dropping the whole event.
        pixel_mask = (arrays["row"] == args.row) & (arrays["col"] == args.col)
        selected_per_event = ak.to_numpy(ak.sum(pixel_mask, axis=1)).astype(np.int64)
        n_events_with_pixel = int(np.count_nonzero(selected_per_event))
        n_duplicate_pixel_events = int(np.count_nonzero(selected_per_event > 1))
        print(
            f"Target pixel occupancy: {n_events_with_pixel}/{len(all_nhits)} events "
            f"contain row={args.row}, col={args.col}"
        )
        if n_duplicate_pixel_events:
            print(
                f"[WARN] {n_duplicate_pixel_events} events contain the target pixel "
                "more than once; all matching hits will be retained."
            )
    else:
        hit_layout_reference = arrays["row"] if has_row_col else arrays["bcid"]
        pixel_mask = ak.ones_like(hit_layout_reference, dtype=np.bool_)

    pixel_mask_flat = ak.to_numpy(
        ak.flatten(pixel_mask, axis=None)
    ).astype(np.bool_)

    hit_counts = ak.to_numpy(
        ak.sum(ak.ones_like(pixel_mask, dtype=np.int64), axis=1)
    ).astype(np.int64)
    n_events = len(all_nhits)
    n_total_hits = len(pixel_mask_flat)
    if int(np.sum(hit_counts)) != n_total_hits:
        raise RuntimeError(
            "Internal hit-alignment error: event hit counts sum to "
            f"{int(np.sum(hit_counts))}, but the pixel mask contains "
            f"{n_total_hits} entries."
        )

    # ROOT branches in this data are mixed: event/l1counter/bcid may contain
    # one value per event, while toa/cal/tot/row/col contain one value per hit.
    # Flatten each branch and infer its storage level from its leaf count.
    def selected_flat_numpy(values, dtype, branch_name):
        try:
            hit_values, storage_level = align_to_hits(values, hit_counts)
        except ValueError as exc:
            raise RuntimeError(f"Cannot align branch '{branch_name}': {exc}.") from None
        print(f"  branch {branch_name:<10}: {storage_level}")
        return hit_values.astype(dtype)[pixel_mask_flat]

    print("\nBranch alignment:")
    hit_event = selected_flat_numpy(arrays["event"], np.int64, "event")
    hit_l1 = selected_flat_numpy(arrays["l1counter"], np.int64, "l1counter")
    hit_bcid = selected_flat_numpy(arrays["bcid"], np.int64, "bcid")
    hit_toa = selected_flat_numpy(arrays["toa_code"], np.float64, "toa_code")
    hit_cal = selected_flat_numpy(arrays["cal_code"], np.float64, "cal_code")
    hit_tot = selected_flat_numpy(arrays["tot_code"], np.float64, "tot_code")

    if has_row_col:
        hit_row = selected_flat_numpy(arrays["row"], np.int64, "row")
        hit_col = selected_flat_numpy(arrays["col"], np.int64, "col")
    else:
        hit_row = np.full(len(hit_l1), -1, dtype=np.int64)
        hit_col = np.full(len(hit_l1), -1, dtype=np.int64)

    sel = np.ones(len(hit_l1), dtype=bool)
    if not args.no_analysis_cuts:
        sel &= (
            (hit_cal > args.cal_lo) & (hit_cal < args.cal_hi) &
            (hit_toa > args.toa_lo) & (hit_toa < args.toa_hi) &
            (hit_tot > args.tot_lo) & (hit_tot < args.tot_hi)
        )
    hit_event = hit_event[sel]
    hit_l1 = hit_l1[sel]
    hit_bcid = hit_bcid[sel]
    hit_toa = hit_toa[sel]
    hit_cal = hit_cal[sel]
    hit_tot = hit_tot[sel]
    hit_row = hit_row[sel]
    hit_col = hit_col[sel]

    print(f"\nSelected target-hit entries after cuts: {len(hit_l1)}")
    if args.require_selected_pixel and has_row_col:
        print(f"Selected pixel requirement: row={args.row}, col={args.col}")
    if len(hit_l1) < 2:
        raise RuntimeError("Not enough selected entries to build consecutive pairs.")

    # Optional low-level diagnostics.
    if args.daq_monitoring:
        save_scatter(
            hit_l1, hit_tot,
            "L1 counter", "TOT code",
            "L1 counter vs. TOT",
            outdir / "l1counter_vs_tot.png",
        )
        save_scatter(
            hit_bcid, hit_tot,
            "BCID", "TOT code",
            "BCID vs. TOT",
            outdir / "bcid_vs_tot.png",
        )

    l1_diff = positive_l1_diff(hit_l1[1:], hit_l1[:-1], args.l1_rollover)
    bcid_diff_signed = wrap_diff(hit_bcid[1:] - hit_bcid[:-1], args.bcid_rollover)
    bcid_diff_mod = (hit_bcid[1:] - hit_bcid[:-1]) % args.bcid_rollover

    print_top_counts("L1 counter difference between consecutive selected hits", l1_diff)
    print_top_counts("signed BCID difference between consecutive selected hits", bcid_diff_signed)
    print_top_counts("modulo BCID difference between consecutive selected hits", bcid_diff_mod)
    print("L1 difference where signed DeltaBCID == expected:",
          np.unique(l1_diff[bcid_diff_signed == expected_bcid], return_counts=True))

    if args.daq_monitoring:
        save_hist(
            l1_diff, safe_hist_bins(l1_diff),
            "ΔL1 counter", "Events",
            "L1-counter difference between consecutive selected hits",
            outdir / "l1diff_consecutive_hits.png",
            logy=True,
        )
        save_hist(
            bcid_diff_signed, safe_hist_bins(bcid_diff_signed),
            "Signed ΔBCID", "Events",
            "BCID difference between consecutive selected hits",
            outdir / "bcid_diff_consecutive_hits.png",
            logy=True,
        )

    # Pair-level absolute TOT difference for consecutive selected hits.
    # Index i corresponds to the candidate pair (hit i, hit i+1).
    tot_diff_abs_all = np.abs(hit_tot[1:] - hit_tot[:-1])

    # FIXED current-setup pair definition.
    pair_mask = (
        (l1_diff == args.pair_l1_diff) &
        (bcid_diff_signed >= expected_lo) &
        (bcid_diff_signed <= expected_hi)
    )

    # Optional pair-level pulse-similarity requirement.
    if args.max_delta_tot is not None:
        if args.max_delta_tot < 0:
            raise ValueError("--max-delta-tot must be non-negative")
        pair_mask &= tot_diff_abs_all <= args.max_delta_tot

    pair_idx = np.where(pair_mask)[0]

    print(
        f"\nFIX pair definition: l1_diff == {args.pair_l1_diff} "
        f"AND signed DeltaBCID in [{expected_lo}, {expected_hi}]"
    )
    if args.max_delta_tot is None:
        print("Pair-level TOT-difference cut: disabled")
    else:
        print(f"Pair-level TOT-difference cut: |TOT1 - TOT2| <= {args.max_delta_tot:g}")
    print(f"Selected FIX pairs: {len(pair_idx)}")
    if len(pair_idx) == 0:
        raise RuntimeError("No FIX pairs found. Try --expected-bcid-window 1 or --no-analysis-cuts.")

    print_top_counts(f"signed DeltaBCID for {tag} pairs", bcid_diff_signed[pair_idx])
    print_top_counts(f"L1 diff for expected-BCID pairs", l1_diff[(bcid_diff_signed >= expected_lo) & (bcid_diff_signed <= expected_hi)])

    p1 = pair_idx
    p2 = pair_idx + 1

    # One CAL value per pixel: the mean CAL code of the selected hits.
    cal_mean = float(np.mean(hit_cal))
    cal_std = float(np.std(hit_cal, ddof=1)) if len(hit_cal) > 1 else 0.0
    if args.cal_mode == "mean":
        cal_p1 = cal_p2 = cal_mean
    else:
        cal_p1, cal_p2 = hit_cal[p1], hit_cal[p2]
    print(f"\nCAL mode: {args.cal_mode} (mean CAL = {cal_mean:.3f}, std = {cal_std:.3f}, "
          f"N hits = {len(hit_cal)})")
    toa_ns_p1 = hit_toa[p1] * 3.125 / cal_p1
    toa_ns_p2 = hit_toa[p2] * 3.125 / cal_p2
    fine_dt = toa_ns_p2 - toa_ns_p1
    # Compute the residual without adding and then subtracting the large
    # nominal pulse separation. This avoids floating-point cancellation:
    #
    #   old: residual = (DeltaBCID * clock + fine_dt) - pulse_gap
    #   new: residual = fine_dt + (DeltaBCID * clock - pulse_gap)
    #
    # For the nominal selection DeltaBCID=2, clock=25 ns, gap=50 ns,
    # the bracket is exactly zero and residual_dt is identical to fine_dt.
    coarse_residual = (
        bcid_diff_signed[pair_idx] * args.bcid_clock_ns
        - args.pulse_gap_ns
    )

    if args.toa_sign == "minus":
        total_dt = (
            bcid_diff_signed[pair_idx] * args.bcid_clock_ns
            - fine_dt
        )
        residual_dt = coarse_residual - fine_dt
    else:
        total_dt = (
            bcid_diff_signed[pair_idx] * args.bcid_clock_ns
            + fine_dt
        )
        residual_dt = fine_dt + coarse_residual

    print("\nFine/residual numerical consistency check:")
    print(
        "  coarse residual values [ns] =",
        np.unique(np.round(coarse_residual, 12), return_counts=True),
    )
    if args.toa_sign == "plus":
        print(
            "  residual_dt identical to fine_dt =",
            np.array_equal(residual_dt, fine_dt),
        )
        print(
            "  max |residual_dt - fine_dt| [ns] =",
            float(np.max(np.abs(residual_dt - fine_dt))),
        )

    fine_fit = fit_core(fine_dt)
    residual_fit = fit_core(residual_dt)

    print(f"\n{'=' * 76}")
    print(f"  Current-setup FIX timing summary: {tag}")
    print(f"  pair cut: l1_diff == {args.pair_l1_diff}, DeltaBCID = {expected_bcid} +/- {args.expected_bcid_window}")
    if args.max_delta_tot is not None:
        print(f"  TOT pair cut: |TOT1 - TOT2| <= {args.max_delta_tot:g}")
    else:
        print("  TOT pair cut: disabled")
    print(f"  N pairs: {len(pair_idx)}")
    print(f"  TOA convention: total_dt = DeltaBCID*{args.bcid_clock_ns:g} ns {'+' if args.toa_sign == 'plus' else '-'} (toa2-toa1)")
    if fine_fit:
        print(f"  fine ΔTOA histogram fit: mu = {fine_fit['mu']:.5f} ns, sigma = {fine_fit['sigma']:.5f} ns = {fine_fit['sigma_ps']:.1f} ps")
    if residual_fit:
        print(
        f"  residual ΔT - {args.pulse_gap_ns:g} ns: "
        f"mu = {residual_fit['mu']:.5f} ± {residual_fit['mu_err']:.5f} ns, "
        f"sigma = {residual_fit['sigma']:.5f} ± {residual_fit['sigma_err']:.5f} ns "
        f"= {residual_fit['sigma_ps']:.1f} ± {residual_fit['sigma_err_ps']:.2f} ps"
        )
    print(f"{'=' * 76}")

    # Correlations for FIX pairs.
    save_hist2d_unitbins(
        hit_tot[p1], hit_tot[p2],
        "Pulse 1 TOT code", "Pulse 2 TOT code",
        "Pulse-to-pulse TOT correlation",
        outdir / f"tot_correlation_{tag}.png",
        logz=True,
    )

    # Per-pulse TOT vs TOA correlations, using the same COLZ-style 2D histogram.
    save_hist2d_unitbins(
        hit_toa[p1], hit_tot[p1],
        "TOA code", "TOT code",
        "Pulse 1: TOA vs. TOT",
        outdir / f"toa_vs_tot_pulse1_{tag}.png",
        logz=True,
        x_bin_width=args.toa_2d_bin_width,
        y_bin_width=1.0,
    )
    save_hist2d_unitbins(
        hit_toa[p2], hit_tot[p2],
        "TOA code", "TOT code",
        "Pulse 2: TOA vs. TOT",
        outdir / f"toa_vs_tot_pulse2_{tag}.png",
        logz=True,
        x_bin_width=args.toa_2d_bin_width,
        y_bin_width=1.0
    )

    # Overlay the per-pulse TOT distributions and report their means.
    tot_p1 = hit_tot[p1]
    tot_p2 = hit_tot[p2]
    delta_tot = tot_p2 - tot_p1
    abs_delta_tot = np.abs(delta_tot)
    tot1_mean = float(np.mean(tot_p1))
    tot2_mean = float(np.mean(tot_p2))

    # Sample standard deviation is retained as a description of the
    # event-by-event spread. The uncertainty used for a future mean-TOT
    # versus bias-voltage scan is the standard error on the mean:
    #     mean_err = std / sqrt(N)
    n_tot1 = int(len(tot_p1))
    n_tot2 = int(len(tot_p2))

    tot1_std = float(np.std(tot_p1, ddof=1)) if n_tot1 > 1 else 0.0
    tot2_std = float(np.std(tot_p2, ddof=1)) if n_tot2 > 1 else 0.0

    tot1_mean_err = float(tot1_std / np.sqrt(n_tot1)) if n_tot1 > 0 else np.nan
    tot2_mean_err = float(tot2_std / np.sqrt(n_tot2)) if n_tot2 > 0 else np.nan

    print("\nTOT distribution summary for selected pulse pairs:")
    print(
        f"  Pulse 1: mean = {tot1_mean:.3f} ± {tot1_mean_err:.3f}, "
        f"std = {tot1_std:.3f}, N = {n_tot1}"
    )
    print(
        f"  Pulse 2: mean = {tot2_mean:.3f} ± {tot2_mean_err:.3f}, "
        f"std = {tot2_std:.3f}, N = {n_tot2}"
    )
    print(f"  Mean difference (Pulse 2 - Pulse 1) = {tot2_mean - tot1_mean:.3f}")
    print(
        f"  |TOT1 - TOT2|: mean = {np.mean(abs_delta_tot):.3f}, "
        f"max = {np.max(abs_delta_tot):.3f}"
    )
    print(
        "  BV-scan values: "
        f"TOT1 = {tot1_mean:.6f} ± {tot1_mean_err:.6f}, "
        f"TOT2 = {tot2_mean:.6f} ± {tot2_mean_err:.6f}"
    )

    fig, ax = plt.subplots(figsize=(8, 6))
    tot_bins = unit_bins(np.concatenate([tot_p1, tot_p2]))
    ax.hist(tot_p1, bins=20, alpha=0.6,
            label=f"Pulse 1: mean={tot1_mean:.2f} ± {tot1_mean_err:.2f}")
    ax.hist(tot_p2, bins=20, alpha=0.6,
            label=f"Pulse 2: mean={tot2_mean:.2f} ± {tot2_mean_err:.2f}")
    ax.axvline(tot1_mean, linestyle="--", linewidth=1)
    ax.axvline(tot2_mean, linestyle="--", linewidth=1)
    ax.set_xlabel("TOT code")
    ax.set_ylabel("Events")
    #ax.set_title("TOT distributions for selected pulse pairs")
    ax.legend(loc="upper right", bbox_to_anchor=(1.0, 0.88), fontsize=LEGEND_FONTSIZE)
    ax.grid(alpha=0.3)
    add_cms_etl_header(plt.gca())
    plt.savefig(outdir / f"tot_per_pulse_{tag}.png", dpi=300)
    plt.close()

    # Distribution of signed and absolute pulse-to-pulse TOT differences.
    save_hist(
        delta_tot,
        unit_bins(delta_tot),
        "TOT2 - TOT1 [code]",
        "Pairs",
        "Signed pulse-to-pulse TOT difference",
        outdir / f"delta_tot_signed_{tag}.png",
    )
    save_hist(
        abs_delta_tot,
        unit_bins(abs_delta_tot),
        "|TOT1 - TOT2| [code]",
        "Pairs",
        "Absolute pulse-to-pulse TOT difference",
        outdir / f"delta_tot_abs_{tag}.png",
    )

    save_scatter(
        hit_bcid[p1], hit_bcid[p2],
        "Pulse 1 BCID", "Pulse 2 BCID",
        "Pulse-to-pulse BCID correlation",
        outdir / f"bcid_correlation_{tag}.png",
    )
    save_scatter(
        toa_ns_p1, toa_ns_p2,
        "Pulse 1 calibrated TOA [ns]",
        "Pulse 2 calibrated TOA [ns]",
        "Pulse-to-pulse calibrated TOA correlation",
        outdir / f"toa_correlation_{tag}.png",
    )
    save_hist(
        bcid_diff_signed[pair_idx],
        safe_hist_bins(bcid_diff_signed[pair_idx]),
        "Signed ΔBCID", "Events",
        "BCID difference for selected pulse pairs",
        outdir / f"bcid_diff_{tag}.png",
        logy=True,
    )

    plot_fit_hist(
        fine_dt,
        fine_fit,
        r"$\Delta$TOA = TOA$_2$ - TOA$_1$ [ns]",
        "",
   #     "Fine time difference between the two pulses",
        outdir / f"delta_toa_fine_{tag}.png",
        bins=args.fit_bins,
        bias_voltage=args.bias_voltage,
    )

    plot_fit_hist(
        residual_dt,
        residual_fit,
        rf"$\Delta t - {args.pulse_gap_ns:g}$ ns [ns]",
        f"Residual relative to the {args.pulse_gap_ns:g} ns pulse separation",
        outdir / f"delta_time_residual_{tag}.png",
        bins=args.fit_bins,
        bias_voltage=args.bias_voltage,
    )

    # Overlay the raw TOA-code distributions, analogous to the TOT distributions.
    toa_p1 = hit_toa[p1]
    toa_p2 = hit_toa[p2]
    toa1_mean = float(np.mean(toa_p1))
    toa2_mean = float(np.mean(toa_p2))
    toa1_std = float(np.std(toa_p1))
    toa2_std = float(np.std(toa_p2))

    print("\nTOA-code distribution summary for selected FIX pairs:")
    print(f"  Pulse 1: mean = {toa1_mean:.3f}, std = {toa1_std:.3f}, N = {len(toa_p1)}")
    print(f"  Pulse 2: mean = {toa2_mean:.3f}, std = {toa2_std:.3f}, N = {len(toa_p2)}")
    print(f"  Mean difference (Pulse 2 - Pulse 1) = {toa2_mean - toa1_mean:.3f}")

    fig, ax = plt.subplots(figsize=(8, 6))
    toa_bins = np.arange(
        np.floor(np.min(np.concatenate([toa_p1, toa_p2])) / args.toa_2d_bin_width) * args.toa_2d_bin_width - 0.5,
        np.ceil(np.max(np.concatenate([toa_p1, toa_p2])) / args.toa_2d_bin_width) * args.toa_2d_bin_width
        + args.toa_2d_bin_width + 0.5,
        args.toa_2d_bin_width,
    )
    ax.hist(toa_p1, bins=toa_bins, alpha=0.6,
#            label=f"Pulse 1: mean={toa1_mean:.2f}, std={toa1_std:.2f}")
            label=f"Pulse 1")
    ax.hist(toa_p2, bins=toa_bins, alpha=0.6,
#            label=f"Pulse 2: mean={toa2_mean:.2f}, std={toa2_std:.2f}")
            label=f"Pulse 2")
#    ax.axvline(toa1_mean, linestyle="--", linewidth=1)
#    ax.axvline(toa2_mean, linestyle="--", linewidth=1)
    ax.set_xlabel("TOA code")
    ax.set_ylabel("Events")
    #ax.set_title("TOA-code distributions for selected pulse pairs")
    ax.legend(loc="upper right", bbox_to_anchor=(1.0, 0.88), fontsize=LEGEND_FONTSIZE)
    ax.grid(alpha=0.3)
    add_cms_etl_header(plt.gca())
    plt.savefig(outdir / f"toa_code_per_pulse_{tag}.png", dpi=300)
    plt.close()

    # Keep the calibrated TOA-in-ns overlay as a separate diagnostic.
    fig, ax = plt.subplots(figsize=(8, 6))
    lo, hi = finite_range(np.concatenate([toa_ns_p1, toa_ns_p2]), pad=0.05)
    bins = np.linspace(lo, hi, 60)
    ax.hist(toa_ns_p1, bins=bins, alpha=0.6, label=f"Pulse 1")
    ax.hist(toa_ns_p2, bins=bins, alpha=0.6, label=f"Pulse 2")
    ax.set_xlabel("Calibrated TOA [ns]")
    ax.set_ylabel("Events")
    #ax.set_title("Calibrated TOA distributions for selected pulse pairs")
    ax.legend(loc="upper right", bbox_to_anchor=(1.0, 0.88), fontsize=LEGEND_FONTSIZE)
    ax.grid(alpha=0.3)
    add_cms_etl_header(plt.gca())
    plt.savefig(outdir / f"toa_ns_per_pulse_{tag}.png", dpi=300)
    plt.close()

    # DeltaT vs DeltaBCID scatter. This should collapse to DeltaBCID=2 for the FIX selection.
    save_scatter(bcid_diff_signed[pair_idx], residual_dt,
                 "Signed ΔBCID", f"residual ΔT to {args.pulse_gap_ns:g} ns [ns]",
                 f"Residual ΔT vs DeltaBCID — {tag}", outdir / f"delta_time_residual_vs_dbcid_{tag}.png")



    print("\nFirst FIX candidates:")
    for idx in pair_idx[:args.nprint]:
        print(
            f"  i={idx:6d}, event=({hit_event[idx]}, {hit_event[idx+1]}), "
            f"l1=({hit_l1[idx]}, {hit_l1[idx+1]}), l1diff={l1_diff[idx]}, "
            f"bcid=({hit_bcid[idx]}, {hit_bcid[idx+1]}), dbcid={bcid_diff_signed[idx]}, "
            f"toa=({hit_toa[idx]:.0f}, {hit_toa[idx+1]:.0f}), "
            f"cal=({hit_cal[idx]:.0f}, {hit_cal[idx+1]:.0f}), "
            f"tot=({hit_tot[idx]:.0f}, {hit_tot[idx+1]:.0f}), "
            f"fine_dt={fine_dt[np.where(pair_idx == idx)[0][0]]:.5f} ns, "
            f"resid={residual_dt[np.where(pair_idx == idx)[0][0]]:.5f} ns"
        )

    summary = {
        "input": str(input_path),
        "output_dir": str(outdir),
        "bias_voltage": args.bias_voltage,
        "pair_definition": {
            "l1_diff": args.pair_l1_diff,
            "pulse_gap_ns": args.pulse_gap_ns,
            "expected_bcid": expected_bcid,
            "expected_bcid_window": args.expected_bcid_window,
            "accepted_signed_bcid_range": [expected_lo, expected_hi],
            "toa_sign": args.toa_sign,
        },
        "selection": {
            "analysis_cuts_enabled": not args.no_analysis_cuts,
            "cal_range_exclusive": [args.cal_lo, args.cal_hi],
            "cal_mode": args.cal_mode,
            "cal_mean": cal_mean,
            "cal_std": cal_std,
            "tot_range_exclusive": [args.tot_lo, args.tot_hi],
            "max_abs_tot_difference": args.max_delta_tot,
            "toa_range_exclusive": [args.toa_lo, args.toa_hi],
            "selected_pixel_required": args.require_selected_pixel,
            "row": args.row if args.require_selected_pixel else None,
            "col": args.col if args.require_selected_pixel else None,
        },
        "plot_settings": {
            "timing_histogram_bins": args.fit_bins,
            "toa_bin_width_codes": args.toa_2d_bin_width,
        },
        "n_selected_hits": int(len(hit_l1)),
        "n_pairs": int(len(pair_idx)),
        "tot_per_pulse": {
            "pulse1": {
                "n": n_tot1,
                "mean": tot1_mean,
                "mean_err": tot1_mean_err,
                "std": tot1_std,
            },
            "pulse2": {
                "n": n_tot2,
                "mean": tot2_mean,
                "mean_err": tot2_mean_err,
                "std": tot2_std,
            },
            "mean_difference_pulse2_minus_pulse1": tot2_mean - tot1_mean,
            "delta_tot_signed_mean": float(np.mean(delta_tot)),
            "delta_tot_signed_std": float(np.std(delta_tot, ddof=1)) if len(delta_tot) > 1 else 0.0,
            "abs_delta_tot_mean": float(np.mean(abs_delta_tot)),
            "abs_delta_tot_std": float(np.std(abs_delta_tot, ddof=1)) if len(abs_delta_tot) > 1 else 0.0,
            "abs_delta_tot_max": float(np.max(abs_delta_tot)),
        },
        "toa_code_per_pulse": {
            "pulse1_mean": toa1_mean,
            "pulse1_std": toa1_std,
            "pulse2_mean": toa2_mean,
            "pulse2_std": toa2_std,
            "mean_difference_pulse2_minus_pulse1": toa2_mean - toa1_mean,
            "histogram_bin_width": args.toa_2d_bin_width,
        },
        "fine_delta_toa_fit": fine_fit,
        "residual_delta_time_fit": residual_fit,
    }
    with open(outdir / f"summary_{tag}.json", "w") as f:
        json.dump(summary, f, indent=2)

    if args.bias_voltage is not None:
        csv_path = (
            Path(args.bv_summary_csv).expanduser().resolve()
            if args.bv_summary_csv
            else outdir / "tot_vs_bv_summary.csv"
        )
        csv_path.parent.mkdir(parents=True, exist_ok=True)

        fieldnames = [
            "bias_voltage",
            "n_pairs",
            "tot1_mean",
            "tot1_mean_err",
            "tot1_std",
            "tot2_mean",
            "tot2_mean_err",
            "tot2_std",
            "max_delta_tot_cut",
            "abs_delta_tot_mean",
            "abs_delta_tot_std",
            "abs_delta_tot_max",
        ]

        row_data = {
            "bias_voltage": args.bias_voltage,
            "n_pairs": int(len(pair_idx)),
            "tot1_mean": tot1_mean,
            "tot1_mean_err": tot1_mean_err,
            "tot1_std": tot1_std,
            "tot2_mean": tot2_mean,
            "tot2_mean_err": tot2_mean_err,
            "tot2_std": tot2_std,
            "max_delta_tot_cut": args.max_delta_tot,
            "abs_delta_tot_mean": float(np.mean(abs_delta_tot)),
            "abs_delta_tot_std": float(np.std(abs_delta_tot, ddof=1)) if len(abs_delta_tot) > 1 else 0.0,
            "abs_delta_tot_max": float(np.max(abs_delta_tot)),
        }

        write_header = not csv_path.exists()
        with open(csv_path, "a", newline="") as csv_file:
            writer = csv.DictWriter(csv_file, fieldnames=fieldnames)
            if write_header:
                writer.writeheader()
            writer.writerow(row_data)

        print(f"[SAVED] BV summary row: {csv_path}")
        print(
            f"  BV={args.bias_voltage:g} V | "
            f"TOT1={tot1_mean:.4f} ± {tot1_std:.4f} (std), "
            f"TOT2={tot2_mean:.4f} ± {tot2_std:.4f} (std)"
        )

    print("\nDefault plot set:")
    print(f"  {outdir / f'tot_correlation_{tag}.png'}")
    print(f"  {outdir / f'tot_vs_toa_pulse1_{tag}.png'}")
    print(f"  {outdir / f'tot_vs_toa_pulse2_{tag}.png'}")
    print(f"  {outdir / f'tot_per_pulse_{tag}.png'}")
    print(f"  {outdir / f'delta_tot_signed_{tag}.png'}")
    print(f"  {outdir / f'delta_tot_abs_{tag}.png'}")
    print(f"  {outdir / f'toa_code_per_pulse_{tag}.png'}")
    print(f"  {outdir / f'delta_toa_fine_{tag}.png'}")
    if args.daq_monitoring:
        print("  Additional low-level diagnostics were also written.")

    print(f"\nDone. Plots and summary saved in: {outdir}")


if __name__ == "__main__":
    main()
