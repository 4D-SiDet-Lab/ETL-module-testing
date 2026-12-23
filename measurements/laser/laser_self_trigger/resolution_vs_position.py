import os
import glob
import json
import math
import argparse
from pathlib import Path
import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")  # Non-interactive backend
import matplotlib.pyplot as plt

parser = argparse.ArgumentParser(description="Plot scan data or compare quadratic row maxima.")
parser.add_argument("--compare-scans", action="store_true",
                    help="Fit the six September scans and compare 1.3 mm row spacing")
parser.add_argument("--compare-tunes", action="store_true",
                    help="Compare Siglent and Tektronix resolution, TOT and laser tune")
parser.add_argument("--compare-generators", action="store_true",
                    help="Make SDG/AWG/AFG comparisons, including SDG 1 ms vs 4 ms")
parser.add_argument("--scan-root", type=Path,
                    default=Path(__file__).resolve().parent / "outputs" / "Sep28",
                    help="Directory containing Siglent and Tektronix tune scans")
args = parser.parse_args()
if args.compare_scans:
    from fit_position_scans import main
    main()
    raise SystemExit(0)

def compare_tune_scans(scan_paths, output_dir, suffix="", save_individual=False):
    instruments = tuple(scan_paths)
    output_dir.mkdir(parents=True, exist_ok=True)
    styles = dict(zip(instruments, (("#1f77b4", "o"), ("#ff7f0e", "s"),
                                   ("#2ca02c", "^"))))
    records = []
    for instrument, scan_path in scan_paths.items():
        point_paths = sorted(scan_path.glob("point_*_tune*"))
        if not point_paths:
            parser.error(f"No tune points found in {scan_path}")
        for point_path in point_paths:
            summary_path = (point_path / "double_pulse_plots_l1diff0_FIX_current_setup"
                            / "summary_l1diff0_dbcid5.json")
            with summary_path.open() as stream:
                summary = json.load(stream)
            fit = summary["fine_delta_toa_fit"]
            if "pixel_sigma_ps" in fit:
                resolution = float(fit["pixel_sigma_ps"])
                uncertainty = float(fit["pixel_sigma_err_ps"])
            else:
                resolution = float(fit["sigma_ps"]) / math.sqrt(2.0)
                uncertainty = float(fit["sigma_err_ps"]) / math.sqrt(2.0)
            if not (math.isfinite(resolution) and resolution > 0
                    and math.isfinite(uncertainty) and uncertainty >= 0):
                parser.error(f"Invalid resolution or uncertainty in {summary_path}")
            record = {
                "instrument": instrument,
                "laser_tune": float(point_path.name.split("tune", 1)[1].split("_", 1)[0]),
                "pixel_resolution_ps": resolution,
                "pixel_resolution_err_ps": uncertainty,
                "n_pairs": summary["n_pairs"],
                "summary_path": str(summary_path.resolve()),
            }
            for pulse in (1, 2):
                stats = summary["tot_per_pulse"][f"pulse{pulse}"]
                mean = float(stats["mean"])
                mean_err = (float(stats["mean_err"]) if "mean_err" in stats
                            else float(stats["std"]) / math.sqrt(stats["n"]))
                if not (math.isfinite(mean) and math.isfinite(mean_err) and mean_err >= 0):
                    parser.error(f"Invalid pulse {pulse} TOT in {summary_path}")
                record[f"tot{pulse}_mean_code"] = mean
                record[f"tot{pulse}_mean_err_code"] = mean_err
            records.append(record)
    comparison = pd.DataFrame(records).sort_values(["instrument", "laser_tune"])
    output_stem = output_dir / f"LaserTune_vs_Resolution{suffix}"
    comparison.to_csv(output_stem.with_suffix(".csv"), index=False)

    def plot_tune_comparison(instruments, destination):
        fig, ax = plt.subplots(figsize=(10, 6), dpi=140)
        for instrument in instruments:
            points = comparison[comparison["instrument"] == instrument]
            color, marker = styles[instrument]
            ax.errorbar(points["laser_tune"].tolist(),
                        points["pixel_resolution_ps"].tolist(),
                        yerr=points["pixel_resolution_err_ps"].tolist(),
                        color=color, marker=marker, markerfacecolor="white",
                        linewidth=1.8, markersize=6, capsize=3, label=instrument)
        ax.set_title("Sep28 self-trigger timing resolution — pixel r3c15")
        ax.set_xlabel("Laser tune")
        ax.set_ylabel(r"Single-pixel timing resolution $\sigma_{\Delta t}/\sqrt{2}$ [ps]")
        ax.set_xticks(sorted(comparison["laser_tune"].unique().tolist()))
        ax.grid(True, linestyle="--", alpha=0.35)
        ax.legend()
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)
        fig.tight_layout()
        for extension in (".png", ".pdf"):
            output = destination.with_suffix(extension)
            fig.savefig(output, dpi=200)
            print(f"Saved {output}")
        plt.close(fig)

    plot_tune_comparison(instruments, output_stem)
    if save_individual:
        for instrument, scan_path in scan_paths.items():
            plot_tune_comparison((instrument,), scan_path / "LaserTune_vs_Resolution")

    def plot_tot_comparison(instruments, destination, versus_resolution=False):
        fig, axes = plt.subplots(1, 2, figsize=(12, 5.5), dpi=140,
                                 sharex=True, sharey=True)
        for pulse, ax in enumerate(axes, start=1):
            for instrument in instruments:
                points = comparison[comparison["instrument"] == instrument].sort_values(
                    f"tot{pulse}_mean_code" if versus_resolution else "laser_tune")
                color, marker = styles[instrument]
                x_column = f"tot{pulse}_mean_code" if versus_resolution else "laser_tune"
                y_column = "pixel_resolution_ps" if versus_resolution else f"tot{pulse}_mean_code"
                yerr_column = ("pixel_resolution_err_ps" if versus_resolution
                               else f"tot{pulse}_mean_err_code")
                ax.errorbar(points[x_column].tolist(), points[y_column].tolist(),
                            xerr=(points[f"tot{pulse}_mean_err_code"].tolist()
                                  if versus_resolution else None),
                            yerr=points[yerr_column].tolist(),
                            color=color, marker=marker, markerfacecolor="white",
                            linewidth=1.8, markersize=5, capsize=3, label=instrument)
            ax.set_title(f"Pulse {pulse}")
            ax.set_xlabel("Mean TOT [code]" if versus_resolution else "Laser tune")
            if not versus_resolution:
                ax.set_xticks(sorted(comparison["laser_tune"].unique().tolist()))
                ax.tick_params(axis="x", labelsize=9, rotation=45)
            ax.grid(True, linestyle="--", alpha=0.35)
            ax.legend(fontsize=9)
            ax.spines["top"].set_visible(False)
            ax.spines["right"].set_visible(False)
        axes[0].set_ylabel(
            r"Single-pixel timing resolution $\sigma_{\Delta t}/\sqrt{2}$ [ps]"
            if versus_resolution else "Mean TOT [code]")
        fig.suptitle("Sep28 self-trigger timing resolution vs mean TOT — pixel r3c15"
                     if versus_resolution else
                     "Sep28 self-trigger mean TOT vs laser tune — pixel r3c15")
        fig.tight_layout()
        for extension in (".png", ".pdf"):
            output = destination.with_suffix(extension)
            fig.savefig(output, dpi=200)
            print(f"Saved {output}")
        plt.close(fig)

    tot_stem = output_dir / f"LaserTune_vs_TOT{suffix}"
    tot_columns = ["instrument", "laser_tune", "tot1_mean_code", "tot1_mean_err_code",
                   "tot2_mean_code", "tot2_mean_err_code", "n_pairs", "summary_path"]
    comparison[tot_columns].to_csv(tot_stem.with_suffix(".csv"), index=False)
    plot_tot_comparison(instruments, tot_stem)
    if save_individual:
        for instrument, scan_path in scan_paths.items():
            plot_tot_comparison((instrument,), scan_path / "LaserTune_vs_TOT")
    tot_resolution_stem = output_dir / f"TOT_vs_Resolution{suffix}"
    comparison.to_csv(tot_resolution_stem.with_suffix(".csv"), index=False)
    plot_tot_comparison(instruments, tot_resolution_stem,
                        versus_resolution=True)
    if save_individual:
        for instrument, scan_path in scan_paths.items():
            plot_tot_comparison((instrument,), scan_path / "TOT_vs_Resolution",
                                versus_resolution=True)
    print(comparison.drop(columns="summary_path").to_string(index=False))
    print(f"Saved {output_stem.with_suffix('.csv')}")
    print(f"Saved {tot_stem.with_suffix('.csv')}")
    print(f"Saved {tot_resolution_stem.with_suffix('.csv')}")


if args.compare_generators:
    root = args.scan_root
    afg = root / "Tektronix_AFG2102C_1ms_r3c15_tune_scan_run1"
    compare_tune_scans({
        "Siglent SDG2122X (4 ms)": root / "Siglent_SDG2122X_4ms_r3c15_tune_scan_run1",
        "Tektronix AWG7000 (4 ms)": root / "Tektronix_AWG7000_r3c15_tune_scan_run1",
        "Tektronix AFG2102C (1 ms)": afg,
    }, root / "comparison_SDG4ms_AWG_AFG1ms")
    compare_tune_scans({
        "Siglent SDG2122X (1 ms)": root / "Siglent_SDG2122X_1ms_r3c15_tune_scan_run1",
        "Tektronix AFG2102C (1 ms)": afg,
    }, root / "comparison_SDG1ms_AFG1ms")
    compare_tune_scans({
        "Siglent SDG2122X (1 ms)": root / "Siglent_SDG2122X_1ms_r3c15_tune_scan_run1",
        "Siglent SDG2122X (4 ms)": root / "Siglent_SDG2122X_4ms_r3c15_tune_scan_run1",
    }, root / "comparison_SDG1ms_SDG4ms")
    raise SystemExit(0)

if args.compare_tunes:
    scan_paths = {}
    for instrument, renamed in (
        ("Siglent", "Siglent_SDG2122X_4ms_r3c15_tune_scan_run1"),
        ("Tektronix", "Tektronix_AWG7000_r3c15_tune_scan_run1"),
    ):
        original = args.scan_root / f"{instrument}_r3c15_tune_scan_run1"
        scan_paths[instrument] = original if original.is_dir() else args.scan_root / renamed
    compare_tune_scans(scan_paths, args.scan_root, suffix="_Siglent_Tektronix",
                       save_individual=True)
    raise SystemExit(0)

curr_directory = os.getcwd()
project_folder = "/home/daq/timing_daq/module_test_sw/laser_self_trigger/outputs/Sep02"
path = f"{curr_directory}/{project_folder}"
filenames = sorted(
    f for f in glob.glob(f"{path}/*")
    if os.path.isdir(f) and "tune" in os.path.basename(f)
)
print(filenames)

laser_tune = []
resolution_ps_after = []
resolution_uncertainty_ps = []
tot1_ns = []
tot1_uncertainty_ns = []
tot2_ns = []
tot2_uncertainty_ns = []
position_y = []

for f in filenames:
    json_path = f"{f}/double_pulse_plots_l1diff0_FIX_current_setup/summary_l1diff0_dbcid5.json"
    print(json_path)
    try:
        # laser_tune.append(int(os.path.basename(f).split("tune", 1)[1].split("_", 1)[0]))
        # position_y.append(float(os.path.basename(f).split("mm_", 1)[0].split("_")[-1]))
        
        with open(json_path, "r") as file:
            content = json.load(file)
        
            # Read or compute single-pixel timing resolution (divide by sqrt(2))
            if "pixel_sigma_ps" in content["fine_delta_toa_fit"]:
                pixel_res = float(content["fine_delta_toa_fit"]["pixel_sigma_ps"])
                pixel_err = float(content["fine_delta_toa_fit"]["pixel_sigma_err_ps"])
            else:
                pixel_res = float(content["fine_delta_toa_fit"]["sigma_ps"]) / math.sqrt(2.0)
                pixel_err = float(content["fine_delta_toa_fit"]["sigma_err_ps"]) / math.sqrt(2.0)
                
            resolution_ps_after.append(pixel_res)
            resolution_uncertainty_ps.append(pixel_err)
        
            tot1_ns.append(float(content["tot_per_pulse"]["pulse1"]["mean"]))
            # Use mean_err if available, fallback to std / sqrt(n)
            tot1_err = content["tot_per_pulse"]["pulse1"].get(
                "mean_err", 
                content["tot_per_pulse"]["pulse1"]["std"] / math.sqrt(content["tot_per_pulse"]["pulse1"]["n"])
            )
            tot1_uncertainty_ns.append(float(tot1_err))
        
            tot2_ns.append(float(content["tot_per_pulse"]["pulse2"]["mean"]))
            tot2_err = content["tot_per_pulse"]["pulse2"].get(
                "mean_err", 
                content["tot_per_pulse"]["pulse2"]["std"] / math.sqrt(content["tot_per_pulse"]["pulse2"]["n"])
            )
            tot2_uncertainty_ns.append(float(tot2_err))
        laser_tune.append(float(os.path.basename(f).split("tune", 1)[1].split("_", 1)[0]))
        position_y.append(float(os.path.basename(f).split("mm_", 1)[0].split("_")[-1]))
    except FileNotFoundError:
        print(f"The summary file: {json_path} wasn't found.")
    except KeyError as e:
        print(f"KeyError: {e} in file {json_path}. Check the JSON structure.")
    except Exception as e:
        print(f"An unexpected error occurred while processing {json_path}: {e}")
data = pd.DataFrame({
    "laser_tune": laser_tune,
    "resolution_ps_after": resolution_ps_after,
    "resolution_uncertainty_ps": resolution_uncertainty_ps,
    "tot1_ns": tot1_ns,
    "tot1_uncertainty_ns": tot1_uncertainty_ns,
    "tot2_ns": tot2_ns,
    "tot2_uncertainty_ns": tot2_uncertainty_ns,
    "position_y": position_y
}).sort_values("laser_tune").reset_index(drop=True)

print(data)

# Extract standard Python lists to avoid NumPy array-wrapper bugs on Python 3.9
tune_vals = [float(x) for x in data["laser_tune"]]
res_vals = [float(x) for x in data["resolution_ps_after"]]
res_errs = [float(x) for x in data["resolution_uncertainty_ps"]]
posY_vals = [float(x) for x in data["position_y"]]

tot_series = [
    ("TOT1", [float(x) for x in data["tot1_ns"]], [float(x) for x in data["tot1_uncertainty_ns"]], "#1f77b4", "o"),
    ("TOT2", [float(x) for x in data["tot2_ns"]], [float(x) for x in data["tot2_uncertainty_ns"]], "#ff7f0e", "s"),
]

# --- Plot 1: TOT vs Pixel Timing Resolution ---
fig, ax = plt.subplots(figsize=(10.5, 6.8), dpi=140)

for label, x_val, x_err, color, marker in tot_series:
    ax.errorbar(
        x_val,
        res_vals,
        xerr=x_err,
        yerr=res_errs,
        color=color,
        linewidth=2,
        marker=marker,
        markersize=6,
        markerfacecolor="white",
        markeredgewidth=1.8,
        capsize=3,
        elinewidth=1.2,
        label=label,
    )

ax.set_title(r"Self-trigger Pixel Timing Resolution ($\sigma_{\mathrm{pixel}}$) vs TOT Code (BV: 230V, Window: 5)", fontsize=15, pad=14)
ax.set_xlabel("TOT Code", fontsize=13)
ax.set_ylabel(r"Pixel timing resolution $\sigma_{\mathrm{pixel}}$ [ps]", fontsize=13)
ax.tick_params(labelsize=11)
ax.grid(True, linestyle="--", alpha=0.5)
ax.legend(frameon=True, fontsize=11)

ax.spines["top"].set_visible(False)
ax.spines["right"].set_visible(False)

plt.tight_layout()
fig.savefig(f"{path}/TOT_vs_Resolution.png", dpi=200)
plt.close(fig)

# --- Plot 2: Laser Tune vs TOT ---
fig, ax = plt.subplots(figsize=(12.5, 6.8), dpi=140)

for label, y_val, y_err, color, marker in tot_series:
    ax.errorbar(
        tune_vals,
        y_val,
        yerr=y_err,
        color=color,
        linewidth=2.2,
        marker=marker,
        markersize=6,
        markerfacecolor="white",
        markeredgewidth=1.8,
        capsize=3,
        elinewidth=1.2,
        label=label,
    )

ax.set_title("TOT Code vs Laser Tune (BV: 230V, Window: 5)", fontsize=16, pad=14)
ax.set_xlabel("Laser Tune", fontsize=13)
ax.set_ylabel("TOT Code", fontsize=13)
ax.set_xticks(tune_vals)
ax.set_xlim(min(tune_vals) - 0.5, max(tune_vals) + 0.5)
ax.tick_params(axis="x", labelsize=9, rotation=45)
ax.tick_params(axis="y", labelsize=11)
ax.grid(True, linestyle="--", alpha=0.5)
ax.legend(frameon=True, fontsize=11)

ax.spines["top"].set_visible(False)
ax.spines["right"].set_visible(False)

plt.tight_layout()
fig.savefig(f"{path}/LaserTune_vs_TOT.png", dpi=200)
plt.close(fig)

# --- Plot 3: Laser Tune vs Pixel Timing Resolution ---
fig, ax = plt.subplots(figsize=(12.5, 6.8), dpi=140)

ax.errorbar(
    tune_vals,
    res_vals,
    yerr=res_errs,
    color="#d62728",
    linewidth=2.5,
    marker="s",
    markersize=6.5,
    markerfacecolor="white",
    markeredgewidth=2,
    capsize=3.5,
    elinewidth=1.4,
    label=r"Pixel Resolution ($\sigma_{\Delta t} / \sqrt{2}$)",
)

ax.set_title(r"Self-trigger Pixel Timing Resolution ($\sigma_{\mathrm{pixel}}$) vs Laser Tune (BV: 230V, Window: 5)", fontsize=15, pad=14)
ax.set_xlabel("Laser TUNE", fontsize=13)
ax.set_ylabel(r"Pixel timing resolution $\sigma_{\mathrm{pixel}}$ [ps]", fontsize=13)
ax.set_xticks(tune_vals)
ax.set_xlim(min(tune_vals) - 0.5, max(tune_vals) + 0.5)
ax.tick_params(axis="x", labelsize=9, rotation=45)
ax.tick_params(axis="y", labelsize=11)
ax.grid(True, linestyle="--", alpha=0.5)
ax.legend(frameon=True, fontsize=11)

ax.spines["top"].set_visible(False)
ax.spines["right"].set_visible(False)

plt.tight_layout()
fig.savefig(f"{path}/LaserTune_vs_Resolution.png", dpi=200)
plt.close(fig)

# --- Plot 4: Position Y vs Pixel Timing Resolution ---
fig, ax = plt.subplots(figsize=(12.5, 6.8), dpi=140)
print(posY_vals)
ax.errorbar(
    posY_vals,
    res_vals,
    yerr=res_errs,
    color="#d62728",
    linewidth=2.5,
    marker="s",
    markersize=6.5,
    markerfacecolor="white",
    markeredgewidth=2,
    capsize=3.5,
    elinewidth=1.4,
    label=r"Pixel Resolution ($\sigma_{\Delta t} / \sqrt{2}$)",
)

ax.set_title(r"Self-trigger Pixel Timing Resolution ($\sigma_{\mathrm{pixel}}$) vs Laser Tune (BV: 230V, Window: 5)", fontsize=15, pad=14)
ax.set_xlabel("Position Y [mm]", fontsize=13)
ax.set_ylabel(r"Pixel timing resolution $\sigma_{\mathrm{pixel}}$ [ps]", fontsize=13)
ax.set_xticks(posY_vals)
ax.set_xlim(min(posY_vals) - 0.5, max(posY_vals) + 0.5)
ax.tick_params(axis="x", labelsize=9, rotation=45)
ax.tick_params(axis="y", labelsize=11)
ax.grid(True, linestyle="--", alpha=0.5)
ax.legend(frameon=True, fontsize=11)

ax.spines["top"].set_visible(False)
ax.spines["right"].set_visible(False)

plt.tight_layout()
fig.savefig(f"{path}/PositionY_vs_Resolution.png", dpi=200)
plt.close(fig)

# --- Plot 5: Position Y vs Mean TOT ---
fig, ax = plt.subplots(figsize=(12.5, 6.8), dpi=140)

for label, y_val, y_err, color, marker in tot_series:
    ax.errorbar(
        posY_vals,
        y_val,
        yerr=y_err,
        color=color,
        linewidth=0,
        marker=marker,
        markersize=6,
        markerfacecolor="white",
        markeredgewidth=1.8,
        capsize=3,
        elinewidth=1.2,
        label=f"Mean {label}",
    )

    # Fit each pulse separately, weighting by its mean TOT uncertainty.
    x = np.asarray(posY_vals, dtype=float)
    y = np.asarray(y_val, dtype=float)
    err = np.asarray(y_err, dtype=float)
    valid = np.isfinite(x) & np.isfinite(y) & np.isfinite(err) & (err > 0)
    if np.unique(x[valid]).size >= 3:
        quadratic = np.polynomial.Polynomial.fit(
            x[valid], y[valid], deg=2, w=1.0 / err[valid]
        )
        # The derivative root gives the vertex in the original position units.
        apex_roots = quadratic.deriv().roots()
        fit_label = f"{label} quadratic fit"
        if len(apex_roots) == 1 and np.isfinite(apex_roots[0]):
            apex_x = float(apex_roots[0])
            fit_label += f" (apex x = {apex_x:.3f} mm)"
            if x[valid].min() <= apex_x <= x[valid].max():
                ax.plot(apex_x, float(quadratic(apex_x)), marker="*",
                        color=color, markersize=12, zorder=5)
                ax.axvline(apex_x, color=color, linestyle=":", linewidth=1.5)
            else:
                fit_label += " [outside scan]"
        fit_x = np.linspace(x[valid].min(), x[valid].max(), 300)
        ax.plot(
            fit_x.tolist(),
            quadratic(fit_x).tolist(),
            color=color,
            linestyle="--",
            linewidth=2,
            label=fit_label,
        )
    else:
        print(f"Skipping {label} quadratic fit: need at least three distinct "
              "positions with finite values and positive uncertainties.")
    
if len(posY_vals) > 30:
    for i in range(6):
        ax.axvline(x=50.8-i*1.3, color="gray", linestyle="--", linewidth=2.2)

ax.set_title(
    "Mean TOT vs Position Y (BV: 230V, Window: 5)",
    fontsize=16,
    pad=14,
)
ax.set_xlabel("Position Y [mm]", fontsize=13)
ax.set_ylabel("Mean TOT Code", fontsize=13)

ax.set_xticks(sorted(set(posY_vals)))
ax.tick_params(axis="x", labelsize=9, rotation=45)
ax.tick_params(axis="y", labelsize=11)
ax.grid(True, linestyle="--", alpha=0.5)
ax.legend(frameon=True, fontsize=11)

ax.spines["top"].set_visible(False)
ax.spines["right"].set_visible(False)

plt.tight_layout()
fig.savefig(f"{path}/PositionY_vs_MeanTOT.png", dpi=200)
plt.close(fig)

print("Saved plots successfully:")
print(f"  {path}/TOT_vs_Resolution.png")
print(f"  {path}/LaserTune_vs_TOT.png")
print(f"  {path}/LaserTune_vs_Resolution.png")
print(f"  {path}/PositionY_vs_Resolution.png")
print(f"  {path}/PositionY_vs_MeanTOT.png")
