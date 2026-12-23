#!/usr/bin/env python3
"""Plot one 16x16 ETROC hitmap from a v11 scan summary.json."""

import argparse
import json
from pathlib import Path

import matplotlib.pyplot as plt
import matplotlib.patheffects as path_effects
import numpy as np
from matplotlib.colors import LogNorm


def trigger_response_map(result):
    """Map selected_pixel_hits onto the trigger row/column scanned at each step."""
    hitmap = np.zeros((16, 16), dtype=float)
    for pixel in result["per_trigger_pixel"]:
        row = int(pixel["trigger_row"])
        col = int(pixel["trigger_col"])
        hitmap[row, col] += float(pixel["selected_pixel_hits"])
    return hitmap


def mean_tot_map(result):
    """Calculate the mean raw TOT code for each scanned trigger pixel."""
    tot_sum = np.zeros((16, 16), dtype=float)
    tot_count = np.zeros((16, 16), dtype=int)

    # In v11, every scan chunk stores its trigger coordinate and all decoded
    # raw TOT codes. The final FIFO-drain chunk has row/col=None and is skipped.
    for chunk in result.get("chunks", []):
        row = chunk.get("trigger_row")
        col = chunk.get("trigger_col")
        if row is None or col is None:
            continue

        values = np.asarray(chunk.get("tot_codes", []), dtype=float)
        values = values[np.isfinite(values)]
        if values.size == 0:
            continue

        row = int(row)
        col = int(col)
        tot_sum[row, col] += values.sum()
        tot_count[row, col] += values.size

    means = np.full((16, 16), np.nan, dtype=float)
    np.divide(tot_sum, tot_count, out=means, where=tot_count > 0)
    return means, tot_count


def load_hitmap(summary_path, source):
    with summary_path.open() as handle:
        summary = json.load(handle)

    result = summary.get("result", summary)
    if source == "trigger":
        hitmap = trigger_response_map(result)
        label = "Selected-pixel hits"
    else:
        hitmap = np.asarray(result["hitmap_16x16"], dtype=float)
        label = "Decoded hits"

    if hitmap.shape != (16, 16):
        raise ValueError(f"Expected a 16x16 hitmap, got {hitmap.shape}")
    mean_tot, tot_count = mean_tot_map(result)
    scan_readout_mode = summary.get("args", {}).get("scan_readout_mode")
    return hitmap, label, mean_tot, tot_count, scan_readout_mode


def plot_hitmap(
    hitmap,
    label,
    mean_tot,
    output_path,
    title,
    use_log,
    annotate,
    show_mean_tot,
    tot_decimals,
):
    fig, ax = plt.subplots(figsize=(8, 7))

    plot_values = hitmap
    norm = None
    if use_log and np.any(hitmap > 0):
        # Mask zeros so the logarithmic scale remains well-defined.
        plot_values = np.ma.masked_less_equal(hitmap, 0)
        norm = LogNorm(vmin=max(1.0, hitmap[hitmap > 0].min()), vmax=hitmap.max())

    image = ax.imshow(
        plot_values,
        origin="lower",
        extent=(-0.5, 15.5, -0.5, 15.5),
        interpolation="nearest",
        cmap="viridis",
        norm=norm,
        aspect="equal",
    )

    ax.set_title(title)
    ax.set_xlabel("Column")
    ax.set_ylabel("Row")
    ax.set_xticks(range(16))
    ax.set_yticks(range(16))
    ax.set_xticks(np.arange(-0.5, 16, 1), minor=True)
    ax.set_yticks(np.arange(-0.5, 16, 1), minor=True)
    ax.grid(which="minor", color="white", linewidth=0.5, alpha=0.25)
    ax.tick_params(which="minor", bottom=False, left=False)

    text_effect = [path_effects.withStroke(linewidth=1.3, foreground="black")]
    for row in range(16):
        for col in range(16):
            if show_mean_tot and np.isfinite(mean_tot[row, col]):
                ax.text(
                    col,
                    row,
                    f"{mean_tot[row, col]:.{tot_decimals}f}",
                    ha="center",
                    va="center",
                    fontsize=5.5,
                    color="white",
                    path_effects=text_effect,
                )
            if annotate and hitmap[row, col] > 0:
                # Keep the hit count separate from the mean-TOT number.
                ax.text(
                    col - 0.39,
                    row + 0.39,
                    f"N={hitmap[row, col]:g}",
                    ha="left",
                    va="top",
                    fontsize=3.8,
                    color="white",
                    path_effects=text_effect,
                )

    if show_mean_tot:
        ax.text(
            0.01,
            1.01,
            "Cell text: mean raw TOT code",
            transform=ax.transAxes,
            ha="left",
            va="bottom",
            fontsize=9,
        )

    fig.colorbar(image, ax=ax, label=label, pad=0.02)
    fig.tight_layout()
    fig.savefig(output_path, dpi=200, bbox_inches="tight")
    plt.close(fig)


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("summary", type=Path, help="Path to the scan run summary.json")
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path("scan_hitmap.png"),
        help="Output image path (default: scan_hitmap.png)",
    )
    parser.add_argument(
        "--source",
        choices=("trigger", "decoded"),
        default="trigger",
        help=(
            "trigger: selected hits at each scanned trigger pixel; "
            "decoded: accumulated result.hitmap_16x16"
        ),
    )
    parser.add_argument("--title", default="ETROC 16x16 scan hitmap")
    parser.add_argument("--log", action="store_true", help="Use a logarithmic color scale")
    parser.add_argument(
        "--no-mean-tot",
        action="store_false",
        dest="show_mean_tot",
        help="Do not overlay the per-pixel mean raw TOT code",
    )
    parser.set_defaults(show_mean_tot=True)
    parser.add_argument(
        "--tot-decimals",
        type=int,
        default=1,
        help="Number of decimal places shown for mean TOT (default: 1)",
    )
    parser.add_argument(
        "--annotate",
        action="store_true",
        help="Also print each pixel's hit count as N=... in the cell corner",
    )
    return parser.parse_args()


def main():
    args = parse_args()
    hitmap, label, mean_tot, tot_count, scan_readout_mode = load_hitmap(
        args.summary.expanduser(), args.source
    )
    output = args.output.expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    plot_hitmap(
        hitmap,
        label,
        mean_tot,
        output,
        args.title,
        args.log,
        args.annotate,
        args.show_mean_tot,
        args.tot_decimals,
    )

    print(f"Saved: {output}")
    print(f"Total hits: {hitmap.sum():g}")
    if np.any(hitmap > 0):
        row, col = np.unravel_index(np.argmax(hitmap), hitmap.shape)
        print(f"Maximum: row={row}, col={col}, hits={hitmap[row, col]:g}")
    if args.show_mean_tot:
        print(f"Pixels with mean TOT: {np.count_nonzero(tot_count)}")
        if scan_readout_mode == "all":
            print(
                "Warning: scan_readout_mode=all; each displayed mean is the mean "
                "of all decoded TOT codes in that trigger-pixel scan chunk."
            )


if __name__ == "__main__":
    main()
