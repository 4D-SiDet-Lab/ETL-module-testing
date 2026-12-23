#!/usr/bin/env python3
import argparse
import json
from pathlib import Path
from collections import Counter

import numpy as np
import matplotlib.pyplot as plt


def load_summary(path):
    with open(path) as f:
        return json.load(f)


def ensure_dir(path):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    return path


def collect_codes(chunks, key):
    vals = []
    for ch in chunks:
        vals.extend(ch.get(key, []))
    return np.asarray(vals)


def savefig(outdir, name):
    path = outdir / name
    plt.tight_layout()
    plt.savefig(path, dpi=160)
    plt.close()
    print(f"[SAVED] {path}")


def plot_chunk_counts(summary, outdir):
    result = summary["result"]
    chunks = result["chunks"]

    chunk = np.asarray([ch["chunk"] for ch in chunks])
    data = np.asarray([ch.get("data", 0) for ch in chunks])
    headers = np.asarray([ch.get("headers", 0) for ch in chunks])
    trailers = np.asarray([ch.get("trailers", 0) for ch in chunks])
    selected = np.asarray([ch.get("selected_pixel_hits", 0) for ch in chunks])

    read_interval = result.get("read_interval", None)
    if read_interval is not None:
        x = chunk * read_interval
        xlabel = "Time [s]"
    else:
        x = chunk
        xlabel = "Chunk index"

    plt.figure(figsize=(10, 5))
    plt.plot(x, data, label="Data")
    plt.plot(x, headers, label="Headers", alpha=0.8)
    plt.plot(x, trailers, label="Trailers", alpha=0.8)
    plt.plot(x, selected, label="Selected pixel hits", alpha=0.8)
    plt.xlabel(xlabel)
    plt.ylabel("Count per chunk")
    plt.title("Chunk-by-chunk decoded counts")
    plt.legend()
    plt.grid(True, alpha=0.3)
    savefig(outdir, "chunk_counts.png")


def plot_event_rate(summary, outdir):
    result = summary["result"]
    snaps = result.get("monitor_snapshots", [])

    if not snaps:
        print("[SKIP] No monitor_snapshots found")
        return

    t = np.asarray([s["elapsed"] for s in snaps])
    event_rate = np.asarray([s.get("event_rate", 0) for s in snaps])
    data_rate = np.asarray([s.get("data_rate", 0) for s in snaps])

    plt.figure(figsize=(10, 5))
    plt.plot(t, event_rate, marker="o", markersize=3, label="EVENT_CNT rate")
    plt.plot(t, data_rate, marker="o", markersize=3, label="Decoded data rate")
    plt.axhline(50.0, linestyle="--", label="Expected 50 Hz from 20 ms period")
    plt.xlabel("Elapsed time [s]")
    plt.ylabel("Rate [Hz]")
    plt.title("DAQ rate stability")
    plt.legend()
    plt.grid(True, alpha=0.3)
    savefig(outdir, "event_rate_stability.png")


def plot_cumulative_events(summary, outdir):
    result = summary["result"]
    chunks = result["chunks"]

    read_interval = result.get("read_interval", 1.0)
    chunk = np.asarray([ch["chunk"] for ch in chunks])
    data = np.asarray([ch.get("data", 0) for ch in chunks])
    selected = np.asarray([ch.get("selected_pixel_hits", 0) for ch in chunks])

    t = chunk * read_interval
    cum_data = np.cumsum(data)
    cum_selected = np.cumsum(selected)

    plt.figure(figsize=(10, 5))
    plt.plot(t, cum_data, label="Cumulative data")
    plt.plot(t, cum_selected, label="Cumulative selected hits", alpha=0.8)

    # 50 Hz expectation, useful for 20 ms period external pulse
    if len(t) > 0:
        plt.plot(t, 50.0 * t, linestyle="--", label="50 Hz expectation")

    plt.xlabel("Time [s]")
    plt.ylabel("Cumulative count")
    plt.title("Cumulative event yield")
    plt.legend()
    plt.grid(True, alpha=0.3)
    savefig(outdir, "cumulative_events.png")


def plot_code_histograms(summary, outdir):
    chunks = summary["result"]["chunks"]

    variables = [
        ("toa_codes", "TOA code", "toa_hist.png"),
        ("tot_codes", "TOT code", "tot_hist.png"),
        ("cal_codes", "CAL code", "cal_hist.png"),
    ]

    for key, label, fname in variables:
        vals = collect_codes(chunks, key)
        if len(vals) == 0:
            print(f"[SKIP] No {key}")
            continue
        
        mean_value = np.mean(vals)

        plt.figure(figsize=(8, 5))
        
        if key == "cal_codes":
            plt.hist(vals, range=(180,190), bins=5)
        elif key == "tot_codes":
            plt.hist(vals, range=(60,120), bins=20)
        elif key == "toa_codes":
            plt.hist(vals, range=(150,600), bins=64)
        else:
            plt.hist(vals, bins=64)
        plt.xlabel(label)
        plt.ylabel("Entries")
        plt.title(f"{label} distribution")
        plt.grid(True, alpha=0.3)
#        plt.legend()

        if key == "toa_codes":
            plt.xlim(0,1000)
        elif key == "tot_codes":
            plt.xlim(60,120)
        elif key == "cal_codes":
            plt.xlim(180,190)
        else:
            plt.xlim(0,300)

        savefig(outdir, fname)


def plot_2d_correlations(summary, outdir):
    chunks = summary["result"]["chunks"]

    toa = collect_codes(chunks, "toa_codes")
    tot = collect_codes(chunks, "tot_codes")
    cal = collect_codes(chunks, "cal_codes")

    n = min(len(toa), len(tot), len(cal))
    if n == 0:
        print("[SKIP] No code arrays for 2D correlations")
        return

    toa = toa[:n]
    tot = tot[:n]
    cal = cal[:n]

    plt.figure(figsize=(7, 6))
    plt.hist2d(toa, tot, bins=64)
    plt.xlabel("TOA code")
    plt.ylabel("TOT code")
    plt.title("TOT vs TOA")
    plt.colorbar(label="Entries")
    savefig(outdir, "tot_vs_toa_2d.png")

    plt.figure(figsize=(7, 6))
    plt.hist2d(cal, tot, bins=64)
    plt.xlabel("CAL code")
    plt.ylabel("TOT code")
    plt.title("TOT vs CAL")
    plt.colorbar(label="Entries")
    savefig(outdir, "tot_vs_cal_2d.png")

    plt.figure(figsize=(7, 6))
    plt.hist2d(toa, cal, bins=64)
    plt.xlabel("TOA code")
    plt.ylabel("CAL code")
    plt.title("CAL vs TOA")
    plt.colorbar(label="Entries")
    savefig(outdir, "cal_vs_toa_2d.png")


def plot_hitmap(summary, outdir):
    hitmap = np.asarray(summary["result"]["hitmap_16x16"])

    plt.figure(figsize=(7, 6))
    plt.imshow(hitmap, origin="lower", aspect="equal")
    plt.xlabel("Column")
    plt.ylabel("Row")
    plt.title("Integrated 16x16 hitmap")
    plt.colorbar(label="Hits")

    # Label nonzero pixels
    rows, cols = np.nonzero(hitmap)
#    for r, c in zip(rows, cols):
#        plt.text(c, r, str(int(hitmap[r, c])), ha="center", va="center")

    savefig(outdir, "hitmap_16x16.png")


def plot_frame_balance(summary, outdir):
    totals = summary["result"]["totals"]

    labels = ["headers", "data", "trailers", "selected_pixel_hits", "unknown"]
    values = [totals.get(k, 0) for k in labels]

    plt.figure(figsize=(8, 5))
    plt.bar(labels, values)
    plt.ylabel("Total count")
    plt.title("Frame balance summary")
    plt.xticks(rotation=25, ha="right")
    plt.grid(True, axis="y", alpha=0.3)
    savefig(outdir, "frame_balance.png")


def plot_top_pixels(summary, outdir):
    top_pixels = summary["result"].get("top_pixels", [])
    if not top_pixels:
        print("[SKIP] No top_pixels")
        return

    labels = [f"r{p['row']} c{p['col']}" for p in top_pixels]
    counts = [p["count"] for p in top_pixels]

    plt.figure(figsize=(8, 5))
    plt.bar(labels, counts)
    plt.ylabel("Hits")
    plt.title("Top hit pixels")
    plt.xticks(rotation=45, ha="right")
    plt.grid(True, axis="y", alpha=0.3)
    savefig(outdir, "top_pixels.png")


def write_text_summary(summary, outdir):
    args = summary["args"]
    result = summary["result"]
    totals = result["totals"]

    duration = result.get("duration", None)
    data = totals.get("data", 0)
    selected = totals.get("selected_pixel_hits", 0)
    event_cnt = result["final_status"].get("event_cnt", None)

    lines = []
    lines.append("Laser self-trigger summary")
    lines.append("==========================")
    lines.append(f"Input output_dir: {args.get('output_dir')}")
    lines.append(f"Pixel: row={args.get('row')}, col={args.get('col')}")
    lines.append(f"DAC: {args.get('dac')}")
    lines.append(f"L1A delay: {args.get('l1a_delay')}")
    lines.append(f"Duration: {duration} s")
    lines.append(f"Read interval: {result.get('read_interval')} s")
    lines.append("")
    lines.append("Totals")
    lines.append("------")
    for k, v in totals.items():
        lines.append(f"{k}: {v}")
    lines.append(f"Final EVENT_CNT: {event_cnt}")
    lines.append(f"Final RX_FIFO: {result['final_status'].get('rx_fifo')}")
    lines.append(f"Bad chunks: {result.get('bad_chunks')}")
    lines.append("")

    if duration:
        lines.append("Rates")
        lines.append("-----")
        lines.append(f"Data rate: {data / duration:.3f} Hz")
        lines.append(f"Selected hit rate: {selected / duration:.3f} Hz")
        if event_cnt is not None:
            lines.append(f"EVENT_CNT rate: {event_cnt / duration:.3f} Hz")
        lines.append(f"Expected cycles at 20 ms period: {duration / 0.020:.1f}")
        lines.append(f"Data / expected 50 Hz cycles: {data / (duration / 0.020):.4f}")

    path = outdir / "plot_summary.txt"
    path.write_text("\n".join(lines))
    print(f"[SAVED] {path}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("summary_json", help="Path to summary.json")
    parser.add_argument(
        "-o", "--outdir",
        default=None,
        help="Output directory for plots. Default: <summary_json_dir>/plots"
    )
    args = parser.parse_args()

    summary_path = Path(args.summary_json)
    summary = load_summary(summary_path)

    outdir = Path(args.outdir) if args.outdir else summary_path.parent / "plots"
    outdir = ensure_dir(outdir)

    write_text_summary(summary, outdir)
    plot_frame_balance(summary, outdir)
    plot_chunk_counts(summary, outdir)
    plot_event_rate(summary, outdir)
    plot_cumulative_events(summary, outdir)
    plot_code_histograms(summary, outdir)
    plot_2d_correlations(summary, outdir)
    plot_hitmap(summary, outdir)
    plot_top_pixels(summary, outdir)

    print("[DONE]")


if __name__ == "__main__":
    main()
