import numpy as np
import matplotlib.pyplot as plt
import pandas as pd
import os
import glob
import json

plt.style.use("seaborn-v0_8-whitegrid")

curr_directory = os.getcwd()
project_folder = "Sep02"
path = f"{curr_directory}/{project_folder}"
filenames = glob.glob(f"{path}/*")
print(filenames)
laser_tune = []
resolution_ps_after = []
resolution_uncertainty_ps = []
tot1_ns = []
tot1_uncertainty_ns = []
tot2_ns = []
tot2_uncertainty_ns = []

for f in filenames:
    laser_tune.append(f.split("tune")[1].split("_")[0])
    with open(f"{f}/double_pulse_plots_l1diff0_FIX_current_setup/summary_l1diff0_dbcid5.json", "r") as file:
        content = json.load(file)
        resolution_ps_after.append(content["fine_delta_toa_fit"]["sigma_ps"])
        resolution_uncertainty_ps.append(content["fine_delta_toa_fit"]["sigma_err_ps"])
        tot1_ns.append(content["tot_per_pulse"]["pulse1"]["mean"])
        tot1_uncertainty_ns.append(content["tot_per_pulse"]["pulse1"]["std"])
        tot2_ns.append(content["tot_per_pulse"]["pulse2"]["mean"])
        tot2_uncertainty_ns.append(content["tot_per_pulse"]["pulse2"]["std"])

data = pd.DataFrame({
    "laser_tune": laser_tune,
    "resolution_ps_after": resolution_ps_after,
    "resolution_uncertainty_ps": resolution_uncertainty_ps,
    "tot1_ns": tot1_ns,
    "tot1_uncertainty_ns": tot1_uncertainty_ns,
    "tot2_ns": tot2_ns,
    "tot2_uncertainty_ns": tot2_uncertainty_ns,
})

print(data)

best_after = data.loc[data["resolution_ps_after"].idxmin()]

tot_series = [
    ("TOT1", "tot1_ns", "tot1_uncertainty_ns", "#1f77b4", "o"),
    ("TOT2", "tot2_ns", "tot2_uncertainty_ns", "#ff7f0e", "s"),
]

fig, ax = plt.subplots(figsize=(10.5, 6.8), dpi=140)

for label, value_col, error_col, color, marker in tot_series:
    ax.errorbar(
        [1,2,3], # list(data[value_col]),
        [1,2,3], # list(data["resolution_ps_after"]),
        # xerr=data[error_col],
        yerr=[1,2,3], # list(data["resolution_uncertainty_ps"]),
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

ax.set_title("Self-trigger Timing Resolution vs TOT Code (BV: 230V, Window: 5)", fontsize=17, pad=14)
ax.set_xlabel("TOT Code", fontsize=14)
ax.set_ylabel("Timing resolution [ps]", fontsize=14)
ax.tick_params(labelsize=11)
ax.grid(True, which="major", linestyle="-", alpha=0.25)
ax.grid(True, which="minor", linestyle=":", alpha=0.18)
ax.minorticks_on()
ax.legend(frameon=True, fontsize=11)

for spine in ["top", "right"]:
    ax.spines[spine].set_visible(False)

plt.tight_layout()
# fig.savefig(f"{path}/TOT_vs_Resolution.png", dpi=200, bbox_inches="tight")
# ax.show()

fig, ax = plt.subplots(figsize=(12.5, 6.8), dpi=140)

for label, value_col, error_col, color, marker in tot_series:
    ax.errorbar(
        [1,2,3], # list(data["laser_tune"]),
        [1,2,3], # list(data[value_col]),
        yerr=[1,2,3], # list(data[error_col]),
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

ax.set_title("TOT Code vs Laser Tune (BV: 230V, Window: 5)", fontsize=17, pad=14)
ax.set_xlabel("Laser Tune", fontsize=14)
ax.set_ylabel("TOT Code", fontsize=14)
ax.set_xticks(data["laser_tune"])
ax.set_xlim(data["laser_tune"].min() - 0.5, data["laser_tune"].max() + 0.5)
ax.tick_params(axis="x", labelsize=9, rotation=45)
ax.tick_params(axis="y", labelsize=11)
ax.grid(True, which="major", linestyle="-", alpha=0.25)
ax.grid(True, which="minor", linestyle=":", alpha=0.18)
ax.minorticks_on()
ax.legend(frameon=True, fontsize=11)

for spine in ["top", "right"]:
    ax.spines[spine].set_visible(False)

plt.tight_layout()
# fig.savefig(f"{path}/BV_vs_tot.png", dpi=200, bbox_inches="tight")
plt.show()

fig, ax = plt.subplots(figsize=(12.5, 6.8), dpi=140)

resolution_series = [
    ("After correction", "resolution_ps_after", "#d62728", "s"),
]

for label, value_col, color, marker in resolution_series:
    ax.errorbar(
        [1,2,3],# list(data["laser_tune"]),
        [1,2,3],# list(data[value_col]),
        yerr=[1,2,3],# list(data["resolution_uncertainty_ps"]),
        color=color,
        linewidth=2.5,
        marker=marker,
        markersize=6.5,
        markerfacecolor="white",
        markeredgewidth=2,
        capsize=3.5,
        elinewidth=1.4,
        label=label,
    )

ax.set_title("Self-trigger Timing Resolution vs Laser Tune (BV: 230V, Window: 5)", fontsize=17, pad=14)
ax.set_xlabel("Laser TUNE", fontsize=14)
ax.set_ylabel("Timing resolution [ps]", fontsize=14)
ax.set_xticks(data["laser_tune"])
ax.set_xlim(data["laser_tune"].min() - 0.5, data["laser_tune"].max() + 1)
ax.tick_params(axis="x", labelsize=9, rotation=45)
ax.tick_params(axis="y", labelsize=11)
ax.grid(True, which="major", linestyle="-", alpha=0.25)
ax.grid(True, which="minor", linestyle=":", alpha=0.18)
ax.minorticks_on()
# ax.legend(frameon=True, fontsize=11, loc="upper right")

for spine in ["top", "right"]:
    ax.spines[spine].set_visible(False)

plt.tight_layout()
# fig.savefig(f"{path}/BV_vs_Resolution_overlay.png", dpi=200, bbox_inches="tight")
plt.show()

