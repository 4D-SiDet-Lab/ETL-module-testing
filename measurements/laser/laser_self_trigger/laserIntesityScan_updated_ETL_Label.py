import os
import glob
import json
import math
import pandas as pd
import matplotlib
matplotlib.use("Agg")  # Non-interactive backend
import matplotlib.pyplot as plt


def add_cms_etl_header(ax):
    """Finalize layout and add CMS-style labels above the existing plot title.

    Call once after all plotting, immediately before savefig. Uses only
    Matplotlib, so each script remains usable without mplhep or helper files.
    """
    fig = ax.figure
    # Keep long existing titles inside the canvas without changing their text.
    fig.canvas.draw()
    title_width = ax.title.get_window_extent(fig.canvas.get_renderer()).width
    max_title_width = 0.95 * fig.bbox.width
    if title_width > max_title_width:
        ax.title.set_fontsize(ax.title.get_fontsize() * max_title_width / title_width)

    # Reserve a separate header row; retain the original title and 300-dpi size.
    fig.tight_layout(rect=(0.0, 0.0, 1.0, 0.90))
    position = ax.get_position()
    header_y = 0.95
    cms = fig.text(
        position.x0, header_y, "CMS", ha="left", va="baseline",
        fontsize=20, fontweight="bold", fontfamily="DejaVu Sans",
    )
    fig.canvas.draw()
    cms_width = cms.get_window_extent(fig.canvas.get_renderer()).width
    gap = 6.0 * fig.dpi / 72.0  # six points, independent of output DPI
    fig.text(
        position.x0 + (cms_width + gap) / fig.bbox.width, header_y,
        "ETL preliminary", ha="left", va="baseline",
        fontsize=15, fontstyle="italic", fontfamily="DejaVu Sans",
    )
    fig.text(
        position.x1, header_y, r"Laser tests at 10$^{\circ}$C",
        ha="right", va="baseline", fontsize=14, fontfamily="DejaVu Sans",
    )

curr_directory = os.getcwd()
project_folder = "outputs/Sep02"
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

for f in filenames:
    laser_tune.append(int(os.path.basename(f).split("tune", 1)[1].split("_", 1)[0]))
    json_path = f"{f}/double_pulse_plots_l1diff0_FIX_current_setup/summary_l1diff0_dbcid5.json"
    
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

data = pd.DataFrame({
    "laser_tune": laser_tune,
    "resolution_ps_after": resolution_ps_after,
    "resolution_uncertainty_ps": resolution_uncertainty_ps,
    "tot1_ns": tot1_ns,
    "tot1_uncertainty_ns": tot1_uncertainty_ns,
    "tot2_ns": tot2_ns,
    "tot2_uncertainty_ns": tot2_uncertainty_ns,
}).sort_values("laser_tune").reset_index(drop=True)

print(data)

# Extract standard Python lists to avoid NumPy array-wrapper bugs on Python 3.9
tune_vals = [float(x) for x in data["laser_tune"]]
res_vals = [float(x) for x in data["resolution_ps_after"]]
res_errs = [float(x) for x in data["resolution_uncertainty_ps"]]

tot_series = [
    ("TOT1", [float(x) for x in data["tot1_ns"]], [float(x) for x in data["tot1_uncertainty_ns"]], "#1f77b4", "o"),
    ("TOT2", [float(x) for x in data["tot2_ns"]], [float(x) for x in data["tot2_uncertainty_ns"]], "#ff7f0e", "s"),
]

# --- Plot 1: TOT vs Pixel Timing Resolution ---
fig, ax = plt.subplots(figsize=(10.5, 6.8), dpi=300)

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

#ax.set_title(r"Self-trigger Pixel Timing Resolution ($\sigma_{\mathrm{pixel}}$) vs TOT Code (BV: 230V, Window: 5)", fontsize=15, pad=14)
ax.set_xlabel("TOT Code", fontsize=13)
ax.set_ylabel(r"Pixel timing resolution $\sigma_{\mathrm{pixel}}$ [ps]", fontsize=13)
ax.tick_params(labelsize=11)
ax.grid(True, linestyle="--", alpha=0.5)
ax.legend(frameon=True, fontsize=11)

ax.spines["top"].set_visible(False)
ax.spines["right"].set_visible(False)

add_cms_etl_header(ax)
fig.savefig(f"{path}/TOT_vs_Resolution.png", dpi=300)
plt.close(fig)

# --- Plot 2: Laser Tune vs TOT ---
fig, ax = plt.subplots(figsize=(12.5, 6.8), dpi=300)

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

#ax.set_title("TOT Code vs Laser Tune (BV: 230V, Window: 5)", fontsize=16, pad=14)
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

add_cms_etl_header(ax)
fig.savefig(f"{path}/LaserTune_vs_TOT.png", dpi=300)
plt.close(fig)

# --- Plot 3: Laser Tune vs Pixel Timing Resolution ---
fig, ax = plt.subplots(figsize=(12.5, 6.8), dpi=300)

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

#ax.set_title(r"Self-trigger Pixel Timing Resolution ($\sigma_{\mathrm{pixel}}$) vs Laser Tune (BV: 230V, Window: 5)", fontsize=15, pad=14)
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

add_cms_etl_header(ax)
fig.savefig(f"{path}/LaserTune_vs_Resolution.png", dpi=300)
plt.close(fig)

print("Saved plots successfully:")
print(f"  {path}/TOT_vs_Resolution.png")
print(f"  {path}/LaserTune_vs_TOT.png")
print(f"  {path}/LaserTune_vs_Resolution.png")
