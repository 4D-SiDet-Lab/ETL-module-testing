"""Shared command-line options and scan planning; --dry-run opens no hardware."""

import argparse
from dataclasses import asdict, fields
from decimal import Decimal
import json
import os
from pathlib import Path

from motion_safety import safe_position_mm
from laser_homing import load_pixel_positions
from pilas_controller import percent, require_laser_port
from .config import Point, Settings
from .scan import run_scan


ROOT = Path(__file__).resolve().parents[1]


def parser_for(kind):
    parser = argparse.ArgumentParser(description=f"Reusable selected-pixel laser {kind}")
    parser.add_argument("--output-dir", required=True, help="New scan directory; existing paths are rejected")
    parser.add_argument("--baseline-yaml", required=True, help="Explicit baseline for every point")
    parser.add_argument("--row", type=int, default=4)
    parser.add_argument("--col", type=int, default=15)
    parser.add_argument("--kcu", default="192.168.0.10")
    parser.add_argument("--rb", type=int, default=0)
    parser.add_argument("--module", type=int, default=1)
    parser.add_argument("--moduleid", type=int, default=667)
    parser.add_argument("--etroc-pos", type=int, default=1)
    parser.add_argument("--configuration", default="modulev2")
    parser.add_argument("--dac-offset", type=int, default=20)
    parser.add_argument("--l1a-delay", type=int, default=36)
    parser.add_argument("--stage-port", default="/dev/ttyUSB0")
    parser.add_argument("--stage-channel", type=int, choices=(1, 2), default=1)
    parser.add_argument("--labjack-port", default="auto")
    parser.add_argument("--pilas-port", default=os.environ.get("PILAS_PORT", "auto"),
                        help="PILAS port; default PILAS_PORT or known-adapter discovery")
    stop = parser.add_mutually_exclusive_group()
    stop.add_argument("--max-events", type=int, help="Hardware event target; default 20000")
    stop.add_argument("--duration", type=float, help="Wall-clock acquisition seconds instead of an event target")
    parser.add_argument("--timeout", type=float, default=180, help="Event-mode timeout; incomplete runs fail")
    for name, default in (("read-interval", .002), ("idle-max-interval", .02),
                          ("counter-interval", .05), ("monitor-interval", 10),
                          ("flush-interval", 1), ("writer-queue-timeout", 10)):
        parser.add_argument("--" + name, type=float, default=default)
    parser.add_argument("--batch-records", type=int, default=1000)
    parser.add_argument("--writer-queue-size", type=int, default=8)
    parser.add_argument("--root-include-raw", action="store_true")
    parser.add_argument("--save-raw-dat", action="store_true")
    parser.add_argument("--save-decoded", action="store_true")
    parser.add_argument("--decode-mode", choices=("auto", "merge-low-high", "merge-high-low", "direct"), default="auto")
    parser.add_argument("--no-analysis", action="store_true")
    parser.add_argument("--dry-run", action="store_true", help="Print validated settings/points without accessing devices")
    if kind == "yz":
        parser.set_defaults(row=3, col=15)
        parser.add_argument("--resume", action="store_true", help="Continue the same grid, retaining completed measurements")
        parser.add_argument("--center-r3", type=safe_position_mm, default=46.867)
        parser.add_argument("--row-spacing", type=float, default=1.3)
        parser.add_argument("--half-width", type=float, default=1.)
        parser.add_argument("--z-start", type=float, default=0.)
        parser.add_argument("--z-stop", type=float, default=2.)
        parser.add_argument("--step", type=float, default=.1)
        parser.add_argument("--tune", type=percent, default=percent("90"))
        parser.add_argument("--rows-json", help="Use per-row fitted Y centers from a `laser_daq rows` scan "
                                                "(snapped to the 0.1 mm grid); replaces --center-r3/--row-spacing")
        parser.add_argument("--z-center", type=float, help="Z window center; with --z-half-width replaces --z-start/--z-stop")
        parser.add_argument("--z-half-width", type=float, default=1.)
        parser.add_argument("--order", choices=("alternate", "ascending"), default="alternate",
                            help="Pixel acquisition order for --rows-json (alternate: 0,15,1,14,...)")
        parser.add_argument("--reference-every", type=int, default=147,
                            help="With --rows-json, re-measure the first row's center every N points (0: never)")
    elif kind == "z scan":
        parser.add_argument("--position", type=safe_position_mm, required=True, help="Fixed Y position")
        parser.add_argument("--start", type=float, default=0.)
        parser.add_argument("--stop", type=float, default=2., help="Inclusive Z end position")
        parser.add_argument("--step", type=float, default=.1)
        parser.add_argument("--tune", type=percent, default=percent("90"))
    elif kind == "qc":
        parser.set_defaults(row=3, col=15)
        parser.add_argument("--y-min", type=safe_position_mm, required=True, help="Cable-clear lower Y bound")
        parser.add_argument("--y-max", type=safe_position_mm, required=True, help="Cable-clear upper Y bound")
        parser.add_argument("--scan-duration", type=float, default=1.0, help="Seconds per discovery/scan/probe point")
        parser.add_argument("--tune", type=percent, default=percent("90"))
    elif kind == "position scan":
        parser.add_argument("--start", type=safe_position_mm, required=True)
        parser.add_argument("--stop", type=safe_position_mm, required=True, help="Excluded end position")
        parser.add_argument("--step", type=float, default=0.1)
        parser.add_argument("--tune", type=percent, default=percent("90"))
    elif kind == "tune scan":
        parser.add_argument("--position", type=safe_position_mm, help="Default: saved TOT1 pixel position")
        parser.add_argument("--pixel-positions", default=None)
        parser.add_argument("--values", nargs="+", type=percent, help="Explicit TUNE sequence, e.g. 90 89 88")
        parser.add_argument("--z", type=float, help="Hold the lab jack at this Z (mm); default leaves Z unchecked")
        parser.add_argument("--start", type=int, default=96)
        parser.add_argument("--midpoint", type=int, default=80)
        parser.add_argument("--end", type=int, default=0)
    else:
        parser.add_argument("--position", "--move_y", type=safe_position_mm, required=True)
        parser.add_argument("--tune", type=percent, required=True)
    return parser


def position_range(start, stop, step):
    start, stop, step = map(lambda value: Decimal(str(value)), (start, stop, step))
    if not all(value.is_finite() for value in (start, stop, step)) or step == 0:
        raise ValueError("Position range must be finite with nonzero step")
    safe_position_mm(start)
    safe_position_mm(stop)
    if (stop - start) * step <= 0:
        raise ValueError("Step must point from start toward stop")
    points = []
    value = start
    while (stop - value) * step > 0:
        points.append(safe_position_mm(value))
        if len(points) > 100000:
            raise ValueError("More than 100000 scan points; check the step size")
        value += step
    return points


def yz_options(args):
    """Resolve --rows-json/--z-center into centers, Z limits and the reference point."""
    args.centers = args.reference = None
    args.center_source = None
    if args.z_center is not None:
        args.z_start = round(args.z_center - args.z_half_width, 9)
        args.z_stop = round(args.z_center + args.z_half_width, 9)
    if args.rows_json:
        from .yz import alternating_order
        rows_report = json.loads(Path(args.rows_json).read_text())
        fitted = {p["row"]: p["fit"]["center_y_mm"] for p in rows_report["pixels"] if p.get("fit")}
        if not fitted:
            raise ValueError(f"No fitted row centers in {args.rows_json}")
        order = alternating_order(fitted) if args.order == "alternate" else sorted(fitted)
        args.centers = {row: fitted[row] for row in order}
        args.center_source = (f"Quadratic mean-TOT centers from {args.rows_json} (snapped to the "
                              f"{args.step} mm grid); acquisition order {args.order}")
        if args.reference_every:
            first = rows_report["pixels"][0]
            z = args.z_center if args.z_center is not None else rows_report["z_mm"]
            args.reference = {"row": first["row"], "y_mm": first["fit"]["center_y_mm"], "z_mm": z,
                              "every": args.reference_every}


def plan(args, kind):
    args.baseline_yaml = str(Path(args.baseline_yaml).expanduser().resolve())
    if kind in ("yz", "z scan") and args.duration is None and args.max_events is None:
        args.duration = 1.0  # Empty-beam bins must finish, too.
    if args.duration is None and args.max_events is None:
        args.max_events = 20000
    settings = Settings(**{field.name: getattr(args, field.name) for field in fields(Settings)})
    settings.reference_args()  # validate baseline contents without opening devices
    if kind == "yz":
        from .yz import grid_plan
        if settings.col != 15:
            raise ValueError("Y–Z scan requires column 15")
        yz_options(args)
        points = [point for pixel in grid_plan(args.center_r3, args.row_spacing, args.half_width,
                  args.z_start, args.z_stop, args.step, float(args.tune), centers=args.centers)
                  for point in pixel["points"]]
    elif kind == "z scan":
        from .yz import inclusive_axis
        points = [Point(args.position, float(args.tune), z)
                  for z in inclusive_axis(args.start, args.stop, args.step)]
    elif kind == "qc":
        from .qc import validate_qc
        validate_qc(settings, args.y_min, args.y_max, args.scan_duration)
        points = []  # current Y and the adaptive centers are read during execution
    elif kind == "position scan":
        points = [Point(pos, float(args.tune)) for pos in position_range(args.start, args.stop, args.step)]
    elif kind == "tune scan":
        position = args.position
        if position is None:
            path = Path(args.pixel_positions) if args.pixel_positions else ROOT / f"outputs/{args.moduleid}/pixel_positions.json"
            data = load_pixel_positions(path, args.stage_channel)
            position = safe_position_mm(data["pixels"][f"r{args.row}c{args.col}"]["position_y_mm"]["TOT1"])
        if args.values is None:
            if not 0 <= args.end <= args.midpoint <= args.start <= 100:
                raise ValueError("Require 0 <= end <= midpoint <= start <= 100")
            # Include the requested end explicitly; do not silently append TUNE 0.
            values = list(range(args.start, args.midpoint, -1)) + list(range(args.midpoint, args.end, -5)) + [args.end]
        else:
            values = args.values
        points = [Point(position, float(tune), args.z) for tune in values]
    else:
        points = [Point(args.position, float(args.tune))]
    if Path(args.output_dir).exists() and not (kind == "yz" and args.resume):
        raise ValueError("Output directory already exists; use a new path")
    return settings, points


def main(kind="acquisition", argv=None):
    parser = parser_for(kind)
    args = parser.parse_args(argv)
    try:
        settings, points = plan(args, kind)
    except (ValueError, KeyError, OSError, argparse.ArgumentTypeError) as exc:
        parser.error(str(exc))
    if args.dry_run:
        report = {"settings": asdict(settings), "points": [asdict(point) for point in points],
                  "analysis": not args.no_analysis, "output_dir": args.output_dir}
        if kind == "yz":
            from .yz import grid_plan
            report["analysis"] = "mean-TOT maps and four-peak angle fit"
            report["yz"] = [{"pixel": f"r{pixel['row']}c15", "center_y_mm": pixel["center_y_mm"],
                             "y_mm": [pixel["y_mm"][0], pixel["y_mm"][-1]],
                             "z_mm": [pixel["z_mm"][0], pixel["z_mm"][-1]], "count": len(pixel["points"])}
                            for pixel in grid_plan(args.center_r3, args.row_spacing, args.half_width,
                                                   args.z_start, args.z_stop, args.step, float(args.tune),
                                                   centers=args.centers)]
            report["yz_reference"] = args.reference
            report["yz_total_points"] = sum(p["count"] for p in report["yz"])
        if kind == "qc":
            from .qc import DISCOVERY_TOT_MARGIN
            report["qc"] = {"rows": [3, 2, 1, 0], "col": 15,
                            "y_limits_mm": [args.y_min, args.y_max], "scan_duration": args.scan_duration,
                            "scan_half_width_mm": 1.0, "step_mm": 0.1, "next_row_offset_mm": -1.3,
                            "initial_position": "measure each allowed pixel separately at current Y; require r3c15 highest mean TOT",
                            "discovery_tot_margin": DISCOVERY_TOT_MARGIN}
        print(json.dumps(report, indent=2))
        return 0
    try:
        require_laser_port(settings.pilas_port)
    except RuntimeError as exc:
        parser.exit(1, f"Error: {exc}\n")
    if kind == "qc":
        from .qc import run_qc
        run_qc(settings, args.output_dir, tune=float(args.tune), y_min=args.y_min,
               y_max=args.y_max, scan_duration=args.scan_duration, analysis=not args.no_analysis)
        return 0
    if kind == "yz":
        from .yz import run_yz
        run_yz(settings, args.output_dir, center_r3=args.center_r3, row_spacing=args.row_spacing,
               half_width=args.half_width, z_start=args.z_start, z_stop=args.z_stop,
               step=args.step, tune=float(args.tune), resume=args.resume, centers=args.centers,
               reference=args.reference, center_source=args.center_source)
        return 0
    run_scan(settings, points, args.output_dir, analysis=not args.no_analysis)
    return 0
