#!/usr/bin/env python3
"""Plot a non-scan v11 ETROC hitmap with per-pixel mean raw TOT codes.

The run-level hit counts come from ``summary.json``. Exact per-pixel mean TOT
values come from the aligned ``row``, ``col``, and ``tot_code`` branches in
``events.root``. The ROOT file is found automatically in the run directory.
"""

import argparse
import json
from pathlib import Path

import matplotlib.patheffects as path_effects
import matplotlib.pyplot as plt
import numpy as np
from matplotlib.colors import LogNorm
from matplotlib.patches import Rectangle


NPIX = 16


def resolve_events_root(summary_path, result, explicit_path=None):
    """Resolve events.root, preferring an explicit path then the run folder."""
    candidates = []
    if explicit_path is not None:
        candidates.append(explicit_path.expanduser())

    # This is portable if summary.json and events.root were copied together.
    candidates.append(summary_path.parent / "events.root")

    recorded = result.get("output_files", {}).get("events_root")
    if recorded:
        candidates.append(Path(recorded).expanduser())

    for candidate in candidates:
        if candidate.is_file():
            return candidate.resolve()

    checked = "\n  ".join(str(path) for path in candidates)
    raise FileNotFoundError(
        "Could not find events.root. Checked:\n  " + checked +
        "\nUse --events-root /path/to/events.root if it is elsewhere."
    )


def aggregate_mean_tot(rows, cols, tots):
    """Aggregate flat row/column/TOT arrays into 16x16 maps."""
    rows = np.asarray(rows, dtype=int)
    cols = np.asarray(cols, dtype=int)
    tots = np.asarray(tots, dtype=float)
    if not (len(rows) == len(cols) == len(tots)):
        raise ValueError(
            "row/col/tot_code lengths do not match: "
            f"{len(rows)}/{len(cols)}/{len(tots)}"
        )

    valid = (
        (rows >= 0)
        & (rows < NPIX)
        & (cols >= 0)
        & (cols < NPIX)
        & np.isfinite(tots)
    )
    rows = rows[valid]
    cols = cols[valid]
    tots = tots[valid]

    counts = np.zeros((NPIX, NPIX), dtype=int)
    sums = np.zeros((NPIX, NPIX), dtype=float)
    np.add.at(counts, (rows, cols), 1)
    np.add.at(sums, (rows, cols), tots)

    means = np.full((NPIX, NPIX), np.nan, dtype=float)
    np.divide(sums, counts, out=means, where=counts > 0)
    return means, counts


def mean_tot_from_root(events_root):
    """Return 16x16 mean TOT and hit-count maps from v11's Events TTree."""
    try:
        import awkward as ak
        import uproot
    except ImportError as exc:
        raise RuntimeError(
            "Reading events.root requires uproot and awkward. Install with: "
            "pip install uproot awkward"
        ) from exc

    with uproot.open(events_root) as root_file:
        if "Events" not in root_file:
            raise KeyError(f"{events_root}: no Events tree")
        tree = root_file["Events"]
        required = {"row", "col", "tot_code"}
        missing = required.difference(tree.keys())
        if missing:
            raise KeyError(f"{events_root}: missing branches {sorted(missing)}")
        arrays = tree.arrays(sorted(required), library="ak")

    rows = ak.to_numpy(ak.flatten(arrays["row"], axis=None))
    cols = ak.to_numpy(ak.flatten(arrays["col"], axis=None))
    tots = ak.to_numpy(ak.flatten(arrays["tot_code"], axis=None))
    return aggregate_mean_tot(rows, cols, tots)


def load_run(summary_path, events_root_override=None):
    with summary_path.open() as handle:
        summary = json.load(handle)

    result = summary.get("result", summary)
    hitmap = np.asarray(result["hitmap_16x16"], dtype=float)
    if hitmap.shape != (NPIX, NPIX):
        raise ValueError(f"Expected hitmap shape (16, 16), got {hitmap.shape}")

    events_root = resolve_events_root(summary_path, result, events_root_override)
    mean_tot, root_counts = mean_tot_from_root(events_root)

    args = summary.get("args", {})
    selected_pixel = (int(args.get("row", -1)), int(args.get("col", -1)))
    pixel_mode = args.get("pixel_mode", "unknown")
    return hitmap, mean_tot, root_counts, selected_pixel, pixel_mode, events_root


def plot_hitmap(
    hitmap,
    mean_tot,
    selected_pixel,
    output_path,
    title,
    use_log=False,
    annotate_count=False,
    tot_decimals=1,
):
    fig, ax = plt.subplots(figsize=(8, 7))

    plot_values = hitmap
    norm = None
    if use_log and np.any(hitmap > 0):
        plot_values = np.ma.masked_less_equal(hitmap, 0)
        positive = hitmap[hitmap > 0]
        norm = LogNorm(vmin=max(1.0, positive.min()), vmax=positive.max())

    image = ax.imshow(
        plot_values,
        origin="lower",
        extent=(-0.5, 15.5, -0.5, 15.5),
        interpolation="nearest",
        cmap="viridis",
        norm=norm,
        aspect="equal",
    )

    ax.set_title(title, pad=28)
    ax.set_xlabel("Column")
    ax.set_ylabel("Row")
    ax.set_xticks(range(NPIX))
    ax.set_yticks(range(NPIX))
    ax.set_xticks(np.arange(-0.5, NPIX, 1), minor=True)
    ax.set_yticks(np.arange(-0.5, NPIX, 1), minor=True)
    ax.grid(which="minor", color="white", linewidth=0.5, alpha=0.25)
    ax.tick_params(which="minor", bottom=False, left=False)

    text_effect = [path_effects.withStroke(linewidth=1.3, foreground="black")]
    for row in range(NPIX):
        for col in range(NPIX):
            if np.isfinite(mean_tot[row, col]):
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
            if annotate_count and hitmap[row, col] > 0:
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

    selected_row, selected_col = selected_pixel
    if 0 <= selected_row < NPIX and 0 <= selected_col < NPIX:
        ax.add_patch(
            Rectangle(
                (selected_col - 0.47, selected_row - 0.47),
                0.94,
                0.94,
                fill=False,
                edgecolor="red",
                linewidth=2.0,
                zorder=5,
            )
        )

    ax.text(
        0.01,
        1.01,
        "Cell text: mean raw TOT code; red box: selected pixel",
        transform=ax.transAxes,
        ha="left",
        va="bottom",
        fontsize=9,
    )
    fig.colorbar(image, ax=ax, label="Decoded hits", pad=0.02)
    fig.tight_layout()
    fig.savefig(output_path, dpi=200, bbox_inches="tight")
    plt.close(fig)


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("summary", type=Path, help="Path to the non-scan summary.json")
    parser.add_argument(
        "--events-root",
        type=Path,
        default=None,
        help="Explicit events.root path; normally found automatically",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path("selected_pixel_hitmap.png"),
    )
    parser.add_argument("--title", default=None)
    parser.add_argument("--log", action="store_true", help="Use a logarithmic hit-count scale")
    parser.add_argument(
        "--annotate-count",
        action="store_true",
        help="Also show hit count as N=... in each occupied cell",
    )
    parser.add_argument("--tot-decimals", type=int, default=1)
    return parser.parse_args()


def main():
    args = parse_args()
    summary_path = args.summary.expanduser().resolve()
    (
        hitmap,
        mean_tot,
        root_counts,
        selected_pixel,
        pixel_mode,
        events_root,
    ) = load_run(summary_path, args.events_root)

    selected_row, selected_col = selected_pixel
    title = args.title or (
        f"ETROC hitmap: selected pixel (row={selected_row}, col={selected_col}), "
        f"mode={pixel_mode}"
    )
    output = args.output.expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    plot_hitmap(
        hitmap,
        mean_tot,
        selected_pixel,
        output,
        title,
        use_log=args.log,
        annotate_count=args.annotate_count,
        tot_decimals=args.tot_decimals,
    )

    difference = np.abs(hitmap - root_counts).sum()
    print(f"Summary: {summary_path}")
    print(f"Events ROOT: {events_root}")
    print(f"Saved: {output}")
    print(f"Summary hit count: {hitmap.sum():g}")
    print(f"ROOT hit count used for mean TOT: {root_counts.sum()}")
    print(f"Pixels with mean TOT: {np.count_nonzero(root_counts)}")
    if difference:
        print(
            "Warning: summary and ROOT pixel counts differ by "
            f"{difference:g} total absolute counts."
        )


if __name__ == "__main__":
    main()
