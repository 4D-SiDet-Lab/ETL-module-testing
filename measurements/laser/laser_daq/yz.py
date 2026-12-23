"""Homed Y/Z raster scans and mean-TOT maps on a common physical grid."""

from contextlib import nullcontext
from copy import deepcopy
from dataclasses import asdict, replace
from functools import lru_cache
import json
import hashlib
import math
from pathlib import Path
import subprocess
import sys
import time

import numpy as np

from .config import Point
from .analysis import AnalysisPool
from .output import write_json
from .qc import ROWS, point_stats
from .scan import run_scan
from .session import HardwareSession
from laser_homing import AXIS_CHANNELS

STEP_MM = 0.1


def inclusive_axis(start, stop, step=STEP_MM):
    if not all(math.isfinite(v) for v in (start, stop, step)) or step <= 0 or stop < start:
        raise ValueError("Require finite start <= stop and positive step")
    count = round((stop - start) / step)
    if not math.isclose(count * step, stop - start, abs_tol=1e-8):
        raise ValueError("Axis span must be an integer number of steps")
    if count > 10000:
        raise ValueError("Too many axis steps")
    return [round(start + i * step, 9) for i in range(count + 1)]


def snap(value, step=STEP_MM):
    """Nearest point of the shared absolute Y lattice (multiples of step)."""
    return round(round(value / step) * step, 9)


def alternating_order(rows):
    """Ends inward (0, 15, 1, 14, ...): row is not monotonic in acquisition time."""
    rows = sorted(rows)
    return [rows[i // 2] if i % 2 == 0 else rows[-1 - i // 2] for i in range(len(rows))]


def grid_plan(center_r3=46.867, row_spacing=1.3, half_width=1.,
              z_start=0., z_stop=2., step=STEP_MM, tune=90., centers=None):
    """Per-pixel snake grids. `centers` ({row: Y}, in scan order) replaces the
    default rows 3..0 at nominal spacing; each is snapped to the shared Y lattice."""
    if not math.isfinite(row_spacing) or row_spacing <= 0 or half_width <= 0:
        raise ValueError("Row spacing and Y half width must be positive")
    if centers is None and not math.isclose(row_spacing / step, round(row_spacing / step), abs_tol=1e-8):
        raise ValueError("Row spacing must align to the shared Y bin grid")
    if centers is not None and (not centers or any(r not in range(16) for r in centers)):
        raise ValueError("Pixel centers need column-15 rows in 0..15")
    z = inclusive_axis(z_start, z_stop, step)
    plan = []
    rows = list(centers) if centers is not None else ROWS
    for row in rows:
        center = (snap(centers[row], step) if centers is not None
                  else round(center_r3 - (3 - row) * row_spacing, 9))
        y = inclusive_axis(center - half_width, center + half_width, step)
        points = [Point(yy, tune, zz) for i, zz in enumerate(z)
                  for yy in (y if i % 2 == 0 else list(reversed(y)))]
        plan.append({"row": row, "center_y_mm": center, "y_mm": y,
                     "z_mm": z, "points": points})
    return plan


def point_diagnostics(directory, row):
    """`point_stats` (same hits/mean_tot) plus scalars for later diagnosis.

    Histograms go to the point's own diagnostics.json so the scan report stays
    small; the full events.root is kept beside it for any further analysis.
    """
    import awkward as ak
    import uproot

    directory = Path(directory)
    with uproot.open(directory / "events.root", handler=uproot.source.file.MemmapSource) as root:
        data = root["Events"].arrays(["row", "col", "tot_code", "toa_code", "cal_code"])
    pixel = (data.row == row) & (data.col == 15)
    tot_all = ak.to_numpy(ak.flatten(data.tot_code[pixel]))
    toa_all = ak.to_numpy(ak.flatten(data.toa_code[pixel]))
    cal_all = ak.to_numpy(ak.flatten(data.cal_code[pixel]))
    cut = (cal_all > 160) & (cal_all < 200) & (tot_all > 0) & (tot_all < 300)
    tot, toa, cal = tot_all[cut], toa_all[cut], cal_all[cut]
    result = {"hits": int(cut.sum()), "mean_tot": float(tot.mean()) if len(tot) else None,
              "hits_all": int(len(tot_all)), "odd_cal_hits": int((cal_all >= 300).sum())}
    if len(tot):
        p10, p50, p90 = np.percentile(tot, [10, 50, 90])
        result.update(tot_std=float(tot.std()), tot_median=float(p50), tot_p10=float(p10),
                      tot_p90=float(p90), toa_mean=float(toa.mean()), toa_std=float(toa.std()),
                      cal_mean=float(cal.mean()), cal_std=float(cal.std()))
        if len(tot) > 10 and toa.std() > 0:
            result["tot_vs_toa_slope"] = float(np.polyfit(toa, tot, 1)[0])  # TOT code per TOA code
    try:
        summary = json.loads((directory / "summary.json").read_text())["result"]
        seconds = summary["trigger_seconds"]
        result.update(trigger_seconds=seconds, lost_words=summary["lost_words_delta"],
                      bad_chunks=len(summary["bad_chunks"]),
                      event_cnt=summary["final_status"]["event_cnt"],
                      rate_hz=summary["totals"]["selected_pixel_hits"] / seconds if seconds else None)
    except (OSError, KeyError, TypeError, ValueError):
        pass
    toa_edges = np.linspace(0, 1024, 9)
    which = np.digitize(toa, toa_edges) - 1
    write_json(directory / "diagnostics.json", {
        **result, "row": row, "col": 15,
        "cuts": "CAL (160,200), TOT (0,300) for the cut statistics",
        "tot_histogram": {"edges": list(range(0, 305, 5)),
                          "counts": np.histogram(tot, bins=range(0, 305, 5))[0].tolist()},
        "toa_histogram": {"edges": list(range(0, 1040, 16)),
                          "counts": np.histogram(toa, bins=range(0, 1040, 16))[0].tolist()},
        "mean_tot_by_toa_bin": {"edges": toa_edges.tolist(),
                                "mean": [float(tot[which == i].mean()) if (which == i).any() else None
                                         for i in range(8)],
                                "hits": [int((which == i).sum()) for i in range(8)]}})
    return result


def fit_paraboloid(pixel, min_hits=100):
    """OLS full quadratic of per-bin means; retain only a concave maximum."""
    samples = [s for s in pixel["samples"] if s["mean_tot"] is not None
               and math.isfinite(s["mean_tot"]) and s["hits"] >= min_hits]
    result = {"pixel": pixel["pixel"], "complete": False, "min_hits": min_hits,
              "sample_count": len(samples),
              "method": "Unweighted OLS mean_tot = c0 + c1*u + c2*v + c3*u^2 + c4*u*v + c5*v^2; u=Y-reference_y, v=Z-reference_z"}
    if len(samples) <= 6:
        result["reason"] = "Need more than six qualifying bins for a full quadratic and residual uncertainty."
        return result
    y = np.array([s["requested_y_mm"] for s in samples])
    z = np.array([s["requested_z_mm"] for s in samples])
    tot = np.array([s["mean_tot"] for s in samples])
    reference = np.array([y.mean(), z.mean()])
    u, v = y - reference[0], z - reference[1]
    design = np.column_stack([np.ones(len(y)), u, v, u*u, u*v, v*v])
    coefficients, _, rank, _ = np.linalg.lstsq(design, tot, rcond=None)
    if rank < 6:
        result["reason"] = "Qualifying bins do not constrain a full two-dimensional quadratic."
        return result
    residual = tot - design @ coefficients
    sse = float(residual @ residual)
    variance = float(np.sum((tot - tot.mean())**2))
    # The SVD avoids squaring the condition number in (X.T X)^-1.
    inverse_design = np.linalg.pinv(design)
    covariance = (sse / (len(y) - 6)) * (inverse_design @ inverse_design.T)
    hessian = np.array([[2*coefficients[3], coefficients[4]],
                        [coefficients[4], 2*coefficients[5]]])
    eigenvalues = np.linalg.eigvalsh(hessian)
    result.update(reference_y_mm=float(reference[0]), reference_z_mm=float(reference[1]),
                  coefficients=coefficients.tolist(), coefficient_covariance=covariance.tolist(),
                  curvature_eigenvalues=eigenvalues.tolist(),
                  residual_rms_tot=float(np.sqrt(sse / len(y))),
                  r_squared=1 - sse / variance if variance > 0 else None)
    if eigenvalues[-1] >= -1e-10 * max(1., float(np.max(abs(eigenvalues)))):
        result["reason"] = "The fitted surface has no stable concave maximum (flat, saddle, or minimum)."
        return result
    offset = np.linalg.solve(hessian, -coefficients[1:3])
    apex = reference + offset
    # Differentiate H*a + linear = 0 with respect to all six coefficients.
    du, dv = offset
    gradient_derivatives = np.array([[0., 1., 0., 2*du, dv, 0.],
                                     [0., 0., 1., 0., du, 2*dv]])
    jacobian = -np.linalg.solve(hessian, gradient_derivatives)
    apex_covariance = jacobian @ covariance @ jacobian.T
    outside = bool(apex[0] < y.min() or apex[0] > y.max()
                   or apex[1] < z.min() or apex[1] > z.max())
    result.update(complete=True, y_mm=float(apex[0]), z_mm=float(apex[1]),
                  mean_tot=float(coefficients[0] + coefficients[1:3] @ offset
                                 + .5 * offset @ hessian @ offset),
                  apex_covariance_mm2=apex_covariance.tolist(),
                  y_standard_error_mm=float(np.sqrt(max(0., apex_covariance[0, 0]))),
                  z_standard_error_mm=float(np.sqrt(max(0., apex_covariance[1, 1]))),
                  extrapolated=outside,
                  fitted_y_range_mm=[float(y.min()), float(y.max())],
                  fitted_z_range_mm=[float(z.min()), float(z.max())])
    return result


@lru_cache(maxsize=8)
def _convolution_quadrature(order):
    nodes, weights = np.polynomial.legendre.leggauss(order)
    return (nodes + 1)/2, weights/2


def gaussian_pixel_surface(y, z, parameters, quadrature_order=48):
    """Full 2D integral of a correlated Gaussian over a rotated rectangular box.

    Parameters: baseline, peak amplitude, center Y/Z, box widths U/V,
    Gaussian sigmas U/V, Gaussian correlation, box rotation in radians.
    An eight-parameter legacy input denotes zero correlation and rotation.
    """
    from scipy.special import ndtr, ndtri
    baseline, amplitude, cy, cz, wu, wv, su, sv = parameters[:8]
    rho, angle = parameters[8:] if len(parameters) == 10 else (0., 0.)
    cosine, sine = np.cos(angle), np.sin(angle)
    dy, dz = np.asarray(y) - cy, np.asarray(z) - cz
    u, v = cosine*dy + sine*dz, -sine*dy + cosine*dz
    nodes, weights = _convolution_quadrature(quadrature_order)

    def rectangle_probability(u, v):
        # Integrate the conditional V distribution against the marginal U
        # Gaussian. A CDF change of variable handles arbitrarily narrow sigmas.
        a, b = (u - wu/2)/su, (u + wu/2)/su
        reflected = a > 0
        lo = ndtr(np.where(reflected, -b, a))
        hi = ndtr(np.where(reflected, -a, b))
        mass = hi - lo
        probability = lo[..., None] + mass[..., None]*nodes
        x = ndtri(np.clip(probability, np.nextafter(0., 1.), np.nextafter(1., 0.)))
        x = np.where(reflected[..., None], -x, x)
        conditional_sigma = sv*np.sqrt(1 - rho*rho)
        lower = (np.asarray(v)[..., None] - wv/2 - rho*sv*x)/conditional_sigma
        upper = (np.asarray(v)[..., None] + wv/2 - rho*sv*x)/conditional_sigma
        # Reflect upper-tail intervals to avoid subtraction of two near-ones.
        conditional_mass = np.where(lower > 0, ndtr(-lower) - ndtr(-upper),
                                     ndtr(upper) - ndtr(lower))
        return mass * (conditional_mass @ weights)

    normalization = rectangle_probability(np.asarray(0.), np.asarray(0.))
    return baseline + amplitude * rectangle_probability(u, v)/normalization


def fit_gaussian_pixel(pixel, min_hits=100):
    """Fit effective projected pixel/laser widths without fixing either width."""
    from scipy.optimize import least_squares
    samples = [s for s in pixel["samples"] if s["mean_tot"] is not None
               and math.isfinite(s["mean_tot"]) and s["hits"] >= min_hits]
    names = ["baseline_tot", "amplitude_tot", "center_y_mm", "center_z_mm",
             "pixel_width_u_mm", "pixel_width_v_mm", "laser_sigma_u_mm", "laser_sigma_v_mm",
             "laser_correlation_uv", "box_rotation_rad"]
    parameter_count = len(names)
    result = {"pixel": pixel["pixel"], "complete": False, "min_hits": min_hits,
              "sample_count": len(samples), "parameter_names": names,
              "method": "Unweighted nonlinear least squares of the full 2D convolution integral of a rotated rectangular pixel and a correlated 2D Gaussian, normalized to unit peak",
              "limitations": ["Assumes a rectangular pixel, a spatially constant Gaussian covariance, and mean TOT proportional to the 2D overlap plus a nonnegative baseline."]}
    if len(samples) <= parameter_count:
        result["reason"] = "Need more than ten qualifying bins for the ten-parameter 2D convolution fit."
        return result
    y = np.array([s["requested_y_mm"] for s in samples])
    z = np.array([s["requested_z_mm"] for s in samples])
    tot = np.array([s["mean_tot"] for s in samples])
    spans = np.array([np.ptp(y), np.ptp(z)])
    if np.any(spans <= 0) or np.ptp(tot) < 1e-8:
        result["reason"] = "Need signal variation and measurements along both axes."
        return result
    reference = np.array([y.mean(), z.mean()])
    yy, zz = y - reference[0], z - reference[1]
    scale = max(1., float(tot.max()))
    # Broad numerical guards, not measurements of either physical width.
    lower = np.r_[0., 0., -3*spans, .001*spans, .0025*spans, -.95, -np.pi/4]
    upper = np.r_[scale, 20*scale, 3*spans, 8*spans, 2*spans, .95, np.pi/4]
    peak = np.argmax(tot)
    center = np.array([yy[peak], zz[peak]])
    candidates = []
    for width_fraction, center_shift, correlation, rotation in (
            (.6, 0., 0., 0.), (1., 0., .4, .2), (1., 0., -.4, -.2),
            (1.5, -.5, .3, -.2), (3., -1.5, -.3, .2)):
        initial = np.r_[max(0., float(tot.min())*.1), float(np.ptp(tot)),
                        center + [0., center_shift*spans[1]],
                        width_fraction*spans, .2*spans, correlation, rotation]
        try:
            fit = least_squares(lambda p: gaussian_pixel_surface(yy, zz, p) - tot,
                                np.clip(initial, lower + 1e-8, upper - 1e-8),
                                bounds=(lower, upper), x_scale="jac", max_nfev=1500,
                                ftol=1e-10, xtol=1e-10, gtol=1e-10)
        except (ValueError, np.linalg.LinAlgError):
            continue
        if fit.success and np.all(np.isfinite(fit.x)):
            candidates.append(fit)
    if not candidates:
        result["reason"] = "None of the multi-start convolution fits converged."
        return result
    best = min(candidates, key=lambda f: f.cost)
    # Equivalent fits within 0.01% of residual SSE reveal starting-point ambiguity.
    equivalent = [f for f in candidates if f.cost - best.cost <= max(1e-8, best.cost*1e-4)]
    # Choose the least extrapolated representative among equivalent solutions.
    def extrapolation(f):
        return float(np.sum(np.maximum(0., np.maximum(
            [yy.min(), zz.min()] - f.x[2:4], f.x[2:4] - [yy.max(), zz.max()])) / spans))
    representative = min(equivalent, key=extrapolation)
    parameters = representative.x.copy()
    parameters[2:4] += reference
    # Use a dimensionless Jacobian for meaningful numerical rank diagnostics.
    parameter_scale = np.r_[scale, scale, spans, spans, spans, 1., 1.]
    jacobian = representative.jac * parameter_scale
    singular = np.linalg.svd(jacobian, compute_uv=False)
    rank = int(np.sum(singular > singular[0]*1e-8))
    covariance = None
    errors = None
    if rank == parameter_count:
        inverse = np.linalg.pinv(jacobian, rcond=1e-8) * parameter_scale[:, None]
        covariance = (2*representative.cost / (len(tot) - parameter_count)) * (inverse @ inverse.T)
        errors = np.sqrt(np.maximum(0., np.diag(covariance)))
    centers = np.array([f.x[2:4] + reference for f in equivalent])
    center_spread = np.ptp(centers, axis=0)
    at_bounds = [names[i] for i in range(parameter_count) if
                 min(representative.x[i] - lower[i], upper[i] - representative.x[i])
                 < 1e-5*(upper[i] - lower[i])]
    center_identified = bool(errors is not None and np.all(errors[2:4] < spans*.25)
                             and np.all(center_spread < spans*.1)
                             and not any(n in at_bounds for n in names[2:]))
    widths_identified = bool(errors is not None and np.all(errors[4:8] < parameters[4:8]*.5)
                             and not any(n in at_bounds for n in names[4:]))
    if not center_identified:
        result["limitations"].append("The center is not constrained: Jacobian rank, large local errors, parameter bounds, or equivalent multi-start centers prevent a reliable center-line fit.")
    if not widths_identified:
        result["limitations"].append("Pixel and laser widths are not separately constrained by this scan under this model.")
    if at_bounds:
        result["limitations"].append("Parameters at numerical bounds: " + ", ".join(at_bounds))
    variance = float(np.sum((tot - tot.mean())**2))
    fitted = gaussian_pixel_surface(y, z, parameters)
    # Check numerical integration independently at twice the fitted order.
    integration_error = float(np.max(abs(fitted - gaussian_pixel_surface(
        y, z, parameters, quadrature_order=96))))
    if integration_error > .05:
        result["limitations"].append("Quadrature convergence error exceeds 0.05 TOT code; this fit is excluded from the center line.")
        center_identified = False
        widths_identified = False
    box_rotation = np.array([[math.cos(parameters[9]), -math.sin(parameters[9])],
                             [math.sin(parameters[9]), math.cos(parameters[9])]])
    su, sv, rho = parameters[6:9]
    laser_covariance = box_rotation @ np.array([[su*su, rho*su*sv],
                                                [rho*su*sv, sv*sv]]) @ box_rotation.T
    result.update(complete=True, parameters=parameters.tolist(),
                  parameter_values=dict(zip(names, parameters.tolist())),
                  parameter_standard_errors=dict(zip(names, errors.tolist())) if errors is not None else None,
                  parameter_covariance=covariance.tolist() if covariance is not None else None,
                  laser_covariance_yz_mm2=laser_covariance.tolist(),
                  quadrature_order=48, quadrature_check_max_error_tot=integration_error,
                  numerical_bounds={n: [float(lo), float(hi)] for n, lo, hi in zip(names, lower, upper)},
                  bounds_coordinate_note="Center bounds are relative to the mean qualifying Y/Z coordinates.",
                  reference_y_mm=float(reference[0]), reference_z_mm=float(reference[1]),
                  jacobian_rank=rank, jacobian_condition_number=float(singular[0]/singular[-1]) if singular[-1] > 0 else None,
                  multistart_count=len(candidates), equivalent_center_range_mm=np.stack([centers.min(axis=0), centers.max(axis=0)]).T.tolist(),
                  center_identified=center_identified, widths_identified=widths_identified,
                  y_mm=float(parameters[2]), z_mm=float(parameters[3]),
                  mean_tot=float(gaussian_pixel_surface(parameters[2], parameters[3], parameters)),
                  apex_covariance_mm2=covariance[2:4, 2:4].tolist() if covariance is not None else None,
                  extrapolated=bool(extrapolation(representative) > 0),
                  residual_rms_tot=math.sqrt(2*representative.cost / len(tot)),
                  r_squared=1 - 2*representative.cost / variance,
                  fitted_y_range_mm=[float(y.min()), float(y.max())],
                  fitted_z_range_mm=[float(z.min()), float(z.max())])
    return result


def t_95(dof):
    """Two-sided 95% Student-t quantile (4.303 for the original four-pixel fit)."""
    from scipy.stats import t
    return float(t.ppf(.975, dof))


def row_of(pixel):
    return int(pixel["pixel"][1:].split("c")[0])


def fit_apex_line(paraboloids, report, model="paraboloid"):
    convolution = model == "gaussian_pixel"
    description = "Gaussian–pixel convolution center" if convolution else "paraboloid apex"
    apexes = [p for p in paraboloids if p["complete"]
              and (not convolution or p["center_identified"])]
    result = {"complete": False, "apexes": apexes, "paraboloids": paraboloids,
              "scan_complete": report["complete"],
              "method": f"OLS z = slope * (y - reference_y) + z_at_reference using one {description} per pixel",
              "limitations": []}
    limitations = result["limitations"]
    if not report["complete"]:
        limitations.append("The scan is incomplete; this fit uses partial measurements.")
    if any(p["extrapolated"] for p in apexes):
        limitations.append(f"At least one {description} is outside its fitted data range; its position and the line depend on model extrapolation.")
    n = len(apexes)
    if n != len(paraboloids) or n < 3 or len({p["y_mm"] for p in apexes}) < 2:
        limitations.append(f"Need a constrained {description} for every pixel (at least three) to fit the angle.")
        return result
    y = np.array([p["y_mm"] for p in apexes])
    z = np.array([p["z_mm"] for p in apexes])
    reference = float(y.mean())
    x = y - reference
    slope, intercept = np.polyfit(x, z, 1)
    sse = float(np.sum((z - slope*x - intercept)**2))
    variance = float(np.sum((z - z.mean())**2))
    leverage = float(x @ x)
    # Propagate both Y and Z apex errors, including their correlation.
    direction = np.array([-slope, 1.])
    position_variances = np.array([max(0., float(direction @ np.array(p["apex_covariance_mm2"]) @ direction))
                                   for p in apexes])
    slope_se = math.sqrt(max(sse / (n - 2) / leverage,
                             float((x*x) @ position_variances) / leverage**2))
    limitations.append(f"Errors are conditional on the {model} model and independent, equal-variance bin residuals; they do not include model or hardware systematics.")
    result.update(complete=True, slope_dz_dy=float(slope), reference_y_mm=reference,
                  z_at_reference_mm=float(intercept), angle_deg=math.degrees(math.atan(slope)),
                  slope_standard_error=slope_se,
                  angle_standard_error_deg=math.degrees(slope_se / (1 + slope**2)),
                  residual_rms_mm=math.sqrt(sse / n),
                  r_squared=1 - sse / variance if variance > 0 else None,
                  resolved_nonzero_slope_95pct=bool(abs(slope) > t_95(n - 2) * slope_se),
                  interpretation="Model-dependent mean-TOT center ridge angle; extrapolated centers do not establish alignment outside the measured range.")
    return result


def maps_and_fit(report, min_hits=100):
    """Max of per-pixel means in each physical bin; never pool the hits."""
    step = report["step_mm"]
    pixels = report["pixels"]
    y_min = min(p["y_mm"][0] for p in pixels)
    y_max = max(p["y_mm"][-1] for p in pixels)
    ys = np.array(inclusive_axis(y_min, y_max, step))
    zs = np.array(pixels[0]["z_mm"])
    combined = np.full((len(zs), len(ys)), np.nan)
    maps, peaks = [], []
    for pixel in pixels:
        image = np.full((len(zs), len(pixel["y_mm"])), np.nan)
        peak_candidates = []
        for sample in pixel["samples"]:
            mean = sample["mean_tot"]
            if mean is None or not math.isfinite(mean) or sample["hits"] < 1:
                continue
            iy = round((sample["requested_y_mm"] - pixel["y_mm"][0]) / step)
            iz = round((sample["requested_z_mm"] - zs[0]) / step)
            gy = round((sample["requested_y_mm"] - y_min) / step)
            image[iz, iy] = mean
            combined[iz, gy] = np.fmax(combined[iz, gy], mean)
            if sample["hits"] >= min_hits:
                peak_candidates.append(sample)
        maps.append(image)
        if peak_candidates:
            peak = max(peak_candidates, key=lambda s: s["mean_tot"])
            # Fit commanded bin centers; retain actual positions in raw samples.
            y, z = peak["requested_y_mm"], peak["requested_z_mm"]
            boundary = (math.isclose(y, pixel["y_mm"][0], abs_tol=1e-8)
                        or math.isclose(y, pixel["y_mm"][-1], abs_tol=1e-8)
                        or math.isclose(z, zs[0], abs_tol=1e-8)
                        or math.isclose(z, zs[-1], abs_tol=1e-8))
            ties = sum(math.isclose(s["mean_tot"], peak["mean_tot"], abs_tol=1e-10)
                       for s in peak_candidates)
            peaks.append({"pixel": pixel["pixel"], "y_mm": y, "z_mm": z,
                          "mean_tot": peak["mean_tot"], "hits": peak["hits"],
                          "boundary": boundary, "tied_maxima": ties})
    fit = {"complete": False, "peaks": peaks, "min_peak_hits": min_hits,
           "scan_complete": report["complete"],
           "method": "OLS z = slope * (y - reference_y) + z_at_reference using one maximum per pixel",
           "bin_width_mm": step}
    n = len(peaks)
    if n == len(pixels) and n >= 3 and len({p["y_mm"] for p in peaks}) >= 2:
        y = np.array([p["y_mm"] for p in peaks])
        z = np.array([p["z_mm"] for p in peaks])
        reference = float(y.mean())
        x = y - reference
        slope, intercept = np.polyfit(x, z, 1)
        residual = z - (slope * x + intercept)
        sse = float(residual @ residual)
        variance = float(np.sum((z - z.mean()) ** 2))
        # A bin center alone resolves position only to the bin width.
        sigma_z = max(math.sqrt(sse / (n - 2)), step / math.sqrt(12))
        slope_se = sigma_z / math.sqrt(float(x @ x))
        limitations = []
        if not report["complete"]:
            limitations.append("The scan is incomplete; this fit uses partial measurements.")
        if any(p["boundary"] for p in peaks):
            limitations.append("At least one maximum lies at a scan boundary; the true peak may be outside the grid.")
        if any(p["tied_maxima"] > 1 for p in peaks):
            limitations.append("At least one pixel has tied maxima; its selected peak is ambiguous.")
        fit.update(complete=True, slope_dz_dy=float(slope), reference_y_mm=reference,
                   z_at_reference_mm=float(intercept), angle_deg=math.degrees(math.atan(slope)),
                   slope_standard_error=slope_se,
                   angle_standard_error_deg=math.degrees(slope_se / (1 + slope**2)),
                   residual_rms_mm=float(np.sqrt(sse / n)),
                   r_squared=(1 - sse / variance) if variance > 0 else None,
                   resolved_nonzero_slope_95pct=bool(abs(slope) > t_95(n - 2) * slope_se),
                   limitations=limitations,
                   interpretation="Angle of the measured mean-TOT ridge; optical alignment can also affect it.")
    else:
        fit["limitations"] = ["Need a signal-bearing maximum for every pixel (at least three) to fit the angle."]
    fit["apex_fit"] = fit_apex_line([fit_paraboloid(p, min_hits) for p in pixels], report)
    surfaces = [fit_gaussian_pixel(p, min_hits) for p in pixels]
    fit["gaussian_step_fit"] = fit_apex_line(surfaces, report, model="gaussian_pixel")
    fit["gaussian_step_fit"]["surfaces"] = fit["gaussian_step_fit"].pop("paraboloids")
    return maps, combined, ys, zs, fit


def plot_maps(directory):
    """Regenerate maps from checkpointed data, including interrupted scans."""
    import json
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    directory = Path(directory)
    report = json.loads((directory / "yz_scan.json").read_text())
    maps, combined, ys, zs, fit = maps_and_fit(report)
    step = report["step_mm"]
    z_edges = np.r_[zs - step / 2, zs[-1] + step / 2]
    finite = combined[np.isfinite(combined)]
    if not len(finite):
        write_json(directory / "angle_fit.json", fit)
        return fit
    vmin, vmax = float(finite.min()), float(finite.max())

    def draw(ax, y, image, title):
        edges = np.r_[np.array(y) - step / 2, y[-1] + step / 2]
        mesh = ax.pcolormesh(edges, z_edges, np.ma.masked_invalid(image),
                             shading="flat", vmin=vmin, vmax=vmax, cmap="viridis")
        ax.set(xlabel="Y position (mm)", ylabel="Z travel from compressed home (mm)", title=title)
        return mesh

    def draw_convolution(ax, pixel, surface):
        if not surface["complete"]:
            return
        y, z = np.meshgrid(pixel["y_mm"], zs)
        fitted = gaussian_pixel_surface(y, z, surface["parameters"])
        ax.contour(y, z, fitted, levels=6, colors="magenta", linewidths=.7, alpha=.7)
        ax.scatter(surface["y_mm"], surface["z_mm"], marker="X", color="magenta",
                   edgecolor="black", zorder=4)
        if not surface["center_identified"]:
            ax.set_title(pixel["pixel"] + " (convolution center unconstrained)")

    # Panels in row order (scans may acquire rows in alternating order).
    order = sorted(range(len(report["pixels"])), key=lambda i: row_of(report["pixels"][i]))
    ncols = math.ceil(math.sqrt(len(order)))
    nrows = math.ceil(len(order) / ncols)
    fig, axes = plt.subplots(nrows, ncols, figsize=(6 * ncols, 4.5 * nrows),
                             constrained_layout=True, squeeze=False)
    for ax in list(axes.flat)[len(order):]:
        ax.axis("off")
    surfaces = fit["gaussian_step_fit"]["surfaces"]
    for i, ax in zip(order, axes.flat):
        pixel, image, surface = report["pixels"][i], maps[i], surfaces[i]
        mesh = draw(ax, pixel["y_mm"], image, pixel["pixel"])
        draw_convolution(ax, pixel, surface)
        single, axis = plt.subplots(figsize=(7, 5), constrained_layout=True)
        single.colorbar(draw(axis, pixel["y_mm"], image, pixel["pixel"]), ax=axis, label="Mean TOT (code)")
        draw_convolution(axis, pixel, surface)
        single.savefig(directory / f"mean_tot_{pixel['pixel']}.png", dpi=160)
        plt.close(single)
    fig.colorbar(mesh, ax=axes.ravel().tolist(), label="Mean TOT (code)")
    fig.suptitle("Y–Z scan (magenta: Gaussian convolved with pixel window)"
                 + (" (incomplete)" if not report["complete"] else ""))
    fig.savefig(directory / "mean_tot_per_pixel.png", dpi=160)
    fig.savefig(directory / "mean_tot_per_pixel.pdf")
    plt.close(fig)
    # Slices through measured bins make the convolution shape reviewable.
    fig, axes = plt.subplots(len(report["pixels"]), 2, figsize=(12, 3*len(report["pixels"])),
                             constrained_layout=True, squeeze=False)
    for pixel, surface, pair in zip(report["pixels"], fit["gaussian_step_fit"]["surfaces"], axes):
        samples = [s for s in pixel["samples"] if s["mean_tot"] is not None
                   and math.isfinite(s["mean_tot"]) and s["hits"] >= 100]
        if not samples or not surface["complete"]:
            for axis in pair:
                axis.set_title(pixel["pixel"] + ": convolution fit unavailable")
            continue
        peak = max(samples, key=lambda s: s["mean_tot"])
        for axis, varying, fixed, values in zip(pair, ["y", "z"], ["z", "y"],
                                                [pixel["y_mm"], pixel["z_mm"]]):
            fixed_position = peak[f"requested_{fixed}_mm"]
            selected = [s for s in samples if math.isclose(s[f"requested_{fixed}_mm"], fixed_position, abs_tol=1e-8)]
            axis.scatter([s[f"requested_{varying}_mm"] for s in selected],
                         [s["mean_tot"] for s in selected], s=18, label="Measured mean TOT")
            coordinates = np.linspace(values[0], values[-1], 250)
            curve = gaussian_pixel_surface(coordinates if varying == "y" else fixed_position,
                                           coordinates if varying == "z" else fixed_position,
                                           surface["parameters"])
            axis.plot(coordinates, curve, color="magenta", label="Gaussian ⊗ pixel fit")
            axis.set(xlabel=f"{varying.upper()} position (mm)", ylabel="Mean TOT (code)",
                     title=f"{pixel['pixel']} at {fixed.upper()}={fixed_position:.3f} mm")
            axis.legend(fontsize=8)
    fig.suptitle("Gaussian–pixel convolution slices (free pixel widths and laser sigmas)")
    fig.savefig(directory / "mean_tot_gaussian_step_profiles.png", dpi=160)
    fig.savefig(directory / "mean_tot_gaussian_step_profiles.pdf")
    plt.close(fig)
    fig, ax = plt.subplots(figsize=(12, 5), constrained_layout=True)
    mesh = draw(ax, ys, combined, "Maximum per-pixel mean TOT in each Y–Z bin"
                + (" (incomplete)" if not report["complete"] else ""))
    for i, peak in enumerate(fit["peaks"]):
        ax.scatter(peak["y_mm"], peak["z_mm"], color="white", edgecolor="black", zorder=3,
                   label="Sampled maxima" if i == 0 else None)
        ax.annotate(peak["pixel"], (peak["y_mm"], peak["z_mm"]), xytext=(4, 7),
                    textcoords="offset points", color="white")
    if fit["complete"]:
        line_y = np.linspace(min(p["y_mm"] for p in fit["peaks"]),
                             max(p["y_mm"] for p in fit["peaks"]), 100)
        line_z = fit["slope_dz_dy"] * (line_y - fit["reference_y_mm"]) + fit["z_at_reference_mm"]
        label = f"Maxima: dZ/dY={fit['slope_dz_dy']:.4f}, angle {fit['angle_deg']:.2f}° ± {fit['angle_standard_error_deg']:.2f}° (1σ)"
        if any(p["boundary"] for p in fit["peaks"]):
            label = f"Maxima: dZ/dY={fit['slope_dz_dy']:.4f}, angle {fit['angle_deg']:.2f}° (boundary limited)"
        ax.plot(line_y, line_z, "w--", label=label)
    apex_fit = fit["apex_fit"]
    for i, apex in enumerate(apex_fit["apexes"]):
        ax.scatter(apex["y_mm"], apex["z_mm"], color="cyan", marker="D", edgecolor="black",
                   zorder=4, label="Paraboloid apexes" if i == 0 else None)
        ax.annotate(apex["pixel"] + (" (extrap.)" if apex["extrapolated"] else ""),
                    (apex["y_mm"], apex["z_mm"]), xytext=(4, -13),
                    textcoords="offset points", color="cyan")
    if apex_fit["complete"]:
        line_y = np.linspace(min(p["y_mm"] for p in apex_fit["apexes"]),
                             max(p["y_mm"] for p in apex_fit["apexes"]), 100)
        line_z = apex_fit["slope_dz_dy"] * (line_y - apex_fit["reference_y_mm"]) + apex_fit["z_at_reference_mm"]
        label = (f"Apexes: dZ/dY={apex_fit['slope_dz_dy']:.4f}, "
                 f"angle {apex_fit['angle_deg']:.2f}° ± {apex_fit['angle_standard_error_deg']:.2f}° (1σ)")
        if any(p["extrapolated"] for p in apex_fit["apexes"]):
            label += " (extrapolated)"
        ax.plot(line_y, line_z, color="cyan", label=label)
    convolution_fit = fit["gaussian_step_fit"]
    for i, surface in enumerate(s for s in convolution_fit["surfaces"] if s["complete"]):
        ax.scatter(surface["y_mm"], surface["z_mm"], color="magenta", marker="X", edgecolor="black",
                   zorder=4, label="Gaussian ⊗ pixel centers (representatives)" if i == 0 else None)
        ax.annotate(surface["pixel"] + (" (unconstrained)" if not surface["center_identified"] else ""),
                    (surface["y_mm"], surface["z_mm"]), xytext=(4, -13),
                    textcoords="offset points", color="magenta", fontsize=8)
    if convolution_fit["complete"]:
        line_y = np.linspace(min(p["y_mm"] for p in convolution_fit["apexes"]),
                             max(p["y_mm"] for p in convolution_fit["apexes"]), 100)
        line_z = convolution_fit["slope_dz_dy"] * (line_y - convolution_fit["reference_y_mm"]) + convolution_fit["z_at_reference_mm"]
        ax.plot(line_y, line_z, color="magenta",
                label=f"Convolution: dZ/dY={convolution_fit['slope_dz_dy']:.4f}, angle {convolution_fit['angle_deg']:.2f}° ± {convolution_fit['angle_standard_error_deg']:.2f}°")
    else:
        ax.plot([], [], color="magenta", label="Convolution line unavailable: centers unconstrained/missing")
    if fit["peaks"] or apex_fit["apexes"] or convolution_fit["surfaces"]:
        ax.legend(loc="upper left", fontsize=8)
    fig.colorbar(mesh, ax=ax, label="Maximum mean TOT (code)")
    fig.savefig(directory / "mean_tot_combined_max.png", dpi=160)
    fig.savefig(directory / "mean_tot_combined_max.pdf")
    plt.close(fig)
    write_json(directory / "angle_fit.json", fit)
    # The ROOT histograms have exactly the same 0.1 mm bin edges and values.
    import uproot
    with uproot.recreate(directory / "mean_tot_maps.root") as root:
        for pixel, image in zip(report["pixels"], maps):
            y = np.array(pixel["y_mm"])
            edges = np.r_[y - step / 2, y[-1] + step / 2]
            root[f"mean_tot_{pixel['pixel']}"] = (image.T, edges, z_edges)
        edges = np.r_[ys - step / 2, ys[-1] + step / 2]
        root["mean_tot_combined_max"] = (combined.T, edges, z_edges)
    return fit


def local_peak_fits(report, half_window=.5, min_hits=100):
    """Paraboloid on bins within +/-half_window (Y and Z) of each pixel's maximum.

    Restricting to the peak avoids biasing the apex with the no-signal wings.
    """
    fits = []
    for pixel in sorted(report["pixels"], key=row_of):
        good = [s for s in pixel["samples"] if s["mean_tot"] is not None
                and math.isfinite(s["mean_tot"]) and s["hits"] >= min_hits]
        if not good:
            fits.append({"pixel": pixel["pixel"], "row": row_of(pixel), "complete": False,
                         "reason": "No qualifying bins"})
            continue
        peak = max(good, key=lambda s: s["mean_tot"])
        near = [s for s in good if abs(s["requested_y_mm"] - peak["requested_y_mm"]) <= half_window + 1e-9
                and abs(s["requested_z_mm"] - peak["requested_z_mm"]) <= half_window + 1e-9]
        fit = fit_paraboloid({"pixel": pixel["pixel"], "samples": near}, min_hits)
        fit.update(row=row_of(pixel), half_window_mm=half_window, peak_bin_mean_tot=peak["mean_tot"],
                   peak_bin_y_mm=peak["requested_y_mm"], peak_bin_z_mm=peak["requested_z_mm"])
        times = [s["time_unix"] for s in pixel["samples"] if s.get("time_unix")]
        if times:
            fit["median_time_unix"] = float(np.median(times))
        fits.append(fit)
    return fits


def line_fit(x, y, sigma=None):
    x, y = np.asarray(x, float), np.asarray(y, float)
    if len(x) < 3 or len(set(x)) < 2:
        return None
    slope, intercept = np.polyfit(x - x.mean(), y, 1)
    residual = y - (slope * (x - x.mean()) + intercept)
    se = math.sqrt(float(residual @ residual) / (len(x) - 2) / float((x - x.mean()) @ (x - x.mean())))
    return {"slope": float(slope), "intercept_at_mean_x": float(intercept), "mean_x": float(x.mean()),
            "slope_standard_error": se, "residual_rms": float(np.sqrt(np.mean(residual ** 2))),
            "resolved_nonzero_slope_95pct": bool(abs(slope) > t_95(len(x) - 2) * se), "n": len(x)}


def diagnose(directory):
    """Tilt test (local apex Z vs Y) and drift checks (reference points vs time)."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    directory = Path(directory)
    report = json.loads((directory / "yz_scan.json").read_text())
    fits = local_peak_fits(report)
    done = [f for f in fits if f.get("complete")]
    references = report.get("references", [])
    t0 = min([r["time_unix"] for r in references if r.get("time_unix")]
             + [f["median_time_unix"] for f in done if f.get("median_time_unix")], default=None)
    result = {"scan_complete": report["complete"], "local_peak_fits": fits,
              "method": "Per-pixel unweighted paraboloid on bins within +/-0.5 mm of the maximum bin "
                        "(>=100 accepted hits); lines are OLS across pixels",
              "apex_z_vs_y": line_fit([f["y_mm"] for f in done], [f["z_mm"] for f in done]),
              "apex_tot_vs_row": line_fit([f["row"] for f in done], [f["mean_tot"] for f in done]),
              "references": references}
    if result["apex_z_vs_y"]:
        slope = result["apex_z_vs_y"]["slope"]
        result["apex_z_vs_y"].update(angle_deg=math.degrees(math.atan(slope)),
                                     z_change_over_scan_mm=slope * (max(f["y_mm"] for f in done)
                                                                    - min(f["y_mm"] for f in done)))
    good_refs = [r for r in references if r.get("mean_tot") is not None and r.get("time_unix")]
    if good_refs and t0:
        result["reference_tot_vs_hours"] = line_fit([(r["time_unix"] - t0) / 3600 for r in good_refs],
                                                    [r["mean_tot"] for r in good_refs])
    write_json(directory / "yz_diagnostics.json", result)

    fig, axes = plt.subplots(2, 2, figsize=(13, 9), constrained_layout=True)
    ax = axes[0, 0]
    if done:
        ax.errorbar([f["y_mm"] for f in done], [f["z_mm"] for f in done],
                    yerr=[f["z_standard_error_mm"] for f in done], fmt="o")
        for f in done:
            ax.annotate(f"r{f['row']}", (f["y_mm"], f["z_mm"]), xytext=(3, 4), textcoords="offset points", fontsize=7)
        line = result["apex_z_vs_y"]
        if line:
            x = np.array([min(f["y_mm"] for f in done), max(f["y_mm"] for f in done)])
            ax.plot(x, line["slope"] * (x - line["mean_x"]) + line["intercept_at_mean_x"], "-",
                    label=f"dZ/dY = {line['slope']:.4f} ± {line['slope_standard_error']:.4f} "
                          f"({line['angle_deg']:.2f}°)")
            ax.legend(fontsize=8)
    ax.set(xlabel="Local apex Y (mm)", ylabel="Local apex Z (mm)", title="Tilt test: peak Z vs Y")
    ax = axes[0, 1]
    if done:
        ax.plot([f["row"] for f in done], [f["mean_tot"] for f in done], "o", label="Local apex")
        ax.plot([f["row"] for f in done], [f["peak_bin_mean_tot"] for f in done], "x", label="Max bin")
        ax.legend(fontsize=8)
    ax.set(xlabel="Row (column 15)", ylabel="Peak mean TOT (code)", title="Peak mean TOT per pixel")
    ax = axes[1, 0]
    if good_refs and t0:
        hours = [(r["time_unix"] - t0) / 3600 for r in good_refs]
        ax.plot(hours, [r["mean_tot"] for r in good_refs], "o-", label="Reference mean TOT")
        if any(r.get("laser_head_temp_c") is not None for r in good_refs):
            twin = ax.twinx()
            twin.plot(hours, [r.get("laser_head_temp_c") for r in good_refs], "s--", color="tab:red", ms=3)
            twin.set_ylabel("Laser head temperature (°C)", color="tab:red")
        ax.legend(fontsize=8, loc="lower left")
    ref_row = report.get("reference", {}).get("row")
    ax.set(xlabel="Hours since start", ylabel="Mean TOT (code)",
           title=f"Drift: reference r{ref_row}c15 at fixed Y/Z" if ref_row is not None else "Drift")
    ax = axes[1, 1]
    timed = [f for f in done if f.get("median_time_unix") and t0]
    if timed:
        ax.scatter([(f["median_time_unix"] - t0) / 3600 for f in timed], [f["mean_tot"] for f in timed],
                   c=[f["row"] for f in timed], cmap="viridis")
        for f in timed:
            ax.annotate(f"r{f['row']}", ((f["median_time_unix"] - t0) / 3600, f["mean_tot"]),
                        xytext=(3, 4), textcoords="offset points", fontsize=7)
    ax.set(xlabel="Pixel acquisition time (hours, median)", ylabel="Local apex mean TOT (code)",
           title="Peak TOT vs acquisition time (time and row decoupled by scan order)")
    fig.suptitle("Y–Z diagnostics" + ("" if report["complete"] else " (incomplete)"))
    fig.savefig(directory / "yz_diagnostics.png", dpi=150)
    plt.close(fig)
    return result


def plot_maps_background(directory):
    """Isolate rendering CPU/GIL work from the hardware owner and ROOT writer."""
    command = [sys.executable, "-c",
               "from laser_daq.yz import plot_maps, diagnose; import sys; plot_maps(sys.argv[1]); diagnose(sys.argv[1])",
               str(directory)]
    with (Path(directory) / "plot_jobs.log").open("a") as log:
        subprocess.run(command, cwd=Path(__file__).resolve().parents[1],
                       stdout=log, stderr=subprocess.STDOUT, check=True, timeout=300)


def run_yz(settings, directory, *, center_r3=46.867, row_spacing=1.3,
           half_width=1., z_start=0., z_stop=2., step=STEP_MM, tune=90., centers=None,
           reference=None, session_factory=HardwareSession, scan_runner=run_scan,
           stats_reader=point_diagnostics, resume=False, plot_runner=plot_maps_background,
           checkpoint_seconds=10., center_source=None):
    """Y–Z snake per pixel; only Y (channel 1) and the lab jack ever move.

    `centers` ({row: Y} in acquisition order) selects the pixels; `reference`
    ({"row", "y_mm", "z_mm", "every"}) re-measures one fixed point before each
    pixel, every `every` points, and at the end, to separate drift from position.
    """
    if settings.col != 15:
        raise ValueError("Y–Z scans require column 15")
    if settings.stage_channel != AXIS_CHANNELS["y"]:
        raise ValueError("Y–Z scans move only Y (channel 1); X (channel 2) is never commanded")
    plan = grid_plan(center_r3, row_spacing, half_width, z_start, z_stop, step, tune, centers=centers)
    args = settings.reference_args()
    for row in [p["row"] for p in plan] + ([reference["row"]] if reference else []):
        if not 0 <= args._applied_dac_map[row][15] < 1023:
            raise ValueError(f"Invalid active DAC for r{row}c15")
    if reference is not None:
        reference = {"row": int(reference["row"]), "y_mm": float(reference["y_mm"]),
                     "z_mm": float(reference["z_mm"]), "every": int(reference["every"])}
        Point(reference["y_mm"], tune, reference["z_mm"])
        if reference["every"] < 1:
            raise ValueError("Reference interval must be positive")
    directory = Path(directory).resolve()
    baseline_hash = hashlib.sha256(Path(settings.baseline_yaml).read_bytes()).hexdigest()
    if resume:
        report = json.loads((directory / "yz_scan.json").read_text())
        if report["complete"]:
            raise ValueError("This scan is already complete")
        if report["settings"] != asdict(settings) or report["step_mm"] != step:
            raise ValueError("Resume settings must match the original scan")
        if report.get("reference") != reference:
            raise ValueError("Resume reference point must match the original scan")
        original_tune = report.get("tune")
        original_hash = report.get("baseline_sha256")
        if original_tune is None or original_hash is None:
            # Read the acquisition manifest for scans created before these fields.
            manifests = sorted(directory.glob("*/scan.json"))
            if not manifests:
                raise ValueError("Cannot verify the interrupted scan's TUNE and baseline")
            original = json.loads(manifests[0].read_text())
            original_tune = original["points"][0]["tune"]
            original_hash = original["baseline_sha256"]
        if original_tune != tune or original_hash != baseline_hash:
            raise ValueError("Resume TUNE and baseline contents must match the original scan")
        for pixel, planned in zip(report["pixels"], plan):
            if (pixel["pixel"] != f"r{planned['row']}c15" or pixel["y_mm"] != planned["y_mm"]
                    or pixel["z_mm"] != planned["z_mm"]):
                raise ValueError("Resume grid must match the original scan")
        if len(report["pixels"]) != len(plan):
            raise ValueError("Resume pixel count does not match")
        report.setdefault("previous_errors", []).append(report.pop("error", None))
        report.pop("plot_error", None)
    else:
        directory.mkdir(parents=True, exist_ok=False)
        report = {"schema_version": 1, "complete": False, "settings": asdict(settings),
                  "step_mm": step, "center_r3_mm": center_r3, "row_spacing_mm": row_spacing,
                  "metric": "mean TOT code, CAL (160,200), TOT (0,300), both pulses",
                  "center_source": center_source or ("r3 default: recent 2026-09-29 determination recorded "
                                                     "in docs/laser_qc.md; other rows offset by nominal 1.3 mm"),
                  "pixel_order": [f"r{p['row']}c15" for p in plan], "reference": reference,
                  "references": [],
                  "pixels": [{"pixel": f"r{p['row']}c15", "center_y_mm": p["center_y_mm"],
                              "y_mm": p["y_mm"], "z_mm": p["z_mm"], "samples": []} for p in plan]}
    report["analysis"] = ("One background worker extracts per-point diagnostics and checkpoints; plots run in "
                          "a separate process while hardware acquires; bounded queue of eight tasks")
    report.update(tune=tune, baseline_sha256=baseline_hash)
    write_json(directory / "yz_scan.json", report)
    start = time.monotonic()
    prior_seconds = report.get("wall_seconds", 0.)
    last_checkpoint = [time.monotonic()]

    def checkpoint(force=False):
        if force or time.monotonic() - last_checkpoint[0] >= checkpoint_seconds:
            write_json(directory / "yz_scan.json", report)
            last_checkpoint[0] = time.monotonic()

    def analyze_point(item, row, pixel):
        """The only writer of `report` while hardware runs."""
        if item is None:  # end of a pixel: checkpoint, then render without stopping acquisition
            checkpoint(force=True)
            try:
                plot_runner(directory)
            except Exception as exc:
                report.setdefault("plot_errors", []).append(repr(exc))
            return
        if "reference" in item:
            record = item["reference"]
            record.update(stats_reader(record["directory"], row))
            report["references"].append(record)
            checkpoint(force=True)
            return
        state = item["state"]
        pixel["samples"].append({"requested_y_mm": item["position_mm"],
            "requested_z_mm": item["z_mm"], "y_mm": state["position_mm"],
            "z_mm": state["z_mm"], "directory": item["directory"],
            "quality_flagged": item["quality_flagged"],
            **{key: state[key] for key in ("time_unix", "laser_head_temp_c", "laser_ext_frequency_hz",
                                            "laser_tune_readback") if key in state},
            **stats_reader(item["directory"], row)})
        checkpoint()

    jobs = AnalysisPool(enabled=True, max_pending=8, worker=analyze_point)
    references_dir = directory / "references"
    reference_count = [len(list(references_dir.glob("ref_*"))) if references_dir.exists() else 0]
    x_end = None
    error = None
    try:
        with session_factory(settings) as session:
            session.require_axes_homed()

            def read_x():
                """Read-only X position, to show it never changed; None if unavailable."""
                reader = getattr(session, "x_readback", None)
                value = reader() if reader is not None else None
                return float(value) if isinstance(value, (int, float)) else None

            x_start = read_x()
            if x_start is not None:
                report.setdefault("x_readback_mm", []).append({"when": "start", "time_unix": time.time(),
                                                              "x_mm": x_start})

            def measure_reference(label):
                if reference is None:
                    return
                session.select_qc_pixels([reference["row"]])
                target = references_dir / f"ref_{reference_count[0]:04d}"
                reference_count[0] += 1
                manifest = scan_runner(replace(settings, row=reference["row"]),
                                       [Point(reference["y_mm"], tune, reference["z_mm"])], target,
                                       analysis=False, session_factory=lambda _: nullcontext(session),
                                       check_external=jobs.check)
                item = manifest["points"][0]
                record = {"label": label, "directory": item["directory"], "row": reference["row"],
                          "requested_y_mm": reference["y_mm"], "requested_z_mm": reference["z_mm"],
                          **{key: item["state"][key] for key in ("time_unix", "laser_head_temp_c",
                                                                 "laser_ext_frequency_hz", "laser_tune_readback",
                                                                 "position_mm", "z_mm") if key in item["state"]}}
                temperatures = getattr(session, "temperatures", lambda: None)()
                if isinstance(temperatures, dict):
                    record["temperatures"] = temperatures
                jobs.submit({"reference": record}, reference["row"], None)

            try:
                for pixel, planned in zip(report["pixels"], plan):
                    row = planned["row"]
                    completed = {(s["requested_y_mm"], s["requested_z_mm"]) for s in pixel["samples"]}
                    remaining = [p for p in planned["points"] if (p.position_mm, p.z_mm) not in completed]
                    if not remaining:
                        continue

                    def collected(item, pixel=pixel, row=row):
                        # Transfer immutable metadata; only the worker writes the report.
                        jobs.submit(deepcopy(item), row, pixel)

                    every = reference["every"] if reference else len(remaining)
                    for part, first in enumerate(range(0, len(remaining), every)):
                        measure_reference(f"before {pixel['pixel']} part {part}")
                        session.select_qc_pixels([row])
                        # Original layout without references; parts only when references split a pixel.
                        base = pixel["pixel"] if reference is None else f"{pixel['pixel']}_part{part:02d}"
                        segment = directory / base
                        attempt = 1
                        while segment.exists():
                            segment = directory / f"{base}_resume_{attempt:04d}"
                            attempt += 1
                        scan_runner(replace(settings, row=row), remaining[first:first + every], segment,
                                    analysis=False, session_factory=lambda _: nullcontext(session),
                                    on_point=collected, check_external=jobs.check)
                    # Queued behind this row's stats, while the next row acquires.
                    jobs.submit(None, None, None)
                measure_reference("end")
                x_end = read_x()
            finally:
                session.disable_qc_pixels()
    except BaseException as exc:
        error = exc
    finally:
        try:
            jobs.close()
        except BaseException as exc:
            if error is None:
                error = exc
            elif error is not exc:
                error.add_note("Background analysis: " + repr(exc))
        # The worker is drained and hardware closed before final report updates.
        if x_end is not None and report.get("x_readback_mm"):
            report["x_readback_mm"].append({"when": "end", "time_unix": time.time(), "x_mm": x_end})
            start_x = report["x_readback_mm"][0]["x_mm"]
            report["x_unchanged"] = abs(x_end - start_x) < 1e-6
        report["complete"] = error is None
        if error is not None:
            report["error"] = repr(error)
        report["wall_seconds"] = prior_seconds + time.monotonic() - start
        write_json(directory / "yz_scan.json", report)
        # Preserve partial data without allowing a plotting error to mask acquisition failure.
        for render in (plot_maps, diagnose):
            try:
                render(directory)
            except Exception as exc:
                report.setdefault("plot_errors", []).append(repr(exc))
                write_json(directory / "yz_scan.json", report)
    if error is not None:
        raise error
    return report
