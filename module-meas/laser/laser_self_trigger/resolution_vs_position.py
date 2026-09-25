import os
import glob
import json
import math
import argparse
import numpy as np
import pandas as pd
import matplotlib
matplotlib.use("Agg")  # Non-interactive backend
import matplotlib.pyplot as plt

parser = argparse.ArgumentParser(description="Plot scan data or compare quadratic row maxima.")
parser.add_argument("--compare-scans", action="store_true",
                    help="Fit the six September scans and compare 1.3 mm row spacing")
args = parser.parse_args()
if args.compare_scans:
    from fit_position_scans import main
    main()
    raise SystemExit(0)

curr_directory = os.getcwd()
project_folder = "Sep14_2"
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
