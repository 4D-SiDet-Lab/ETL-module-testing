"""Shared command-line options and scan planning; --dry-run opens no hardware."""

import argparse
from dataclasses import asdict, fields
from decimal import Decimal
import json
from pathlib import Path

from motion_safety import safe_position_mm
from laser_homing import load_pixel_positions
from pilas_controller import percent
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
    parser.add_argument("--pilas-port", default="/dev/ttyUSB1")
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
    if kind == "qc":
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


def plan(args, kind):
    args.baseline_yaml = str(Path(args.baseline_yaml).expanduser().resolve())
    if args.duration is None and args.max_events is None:
        args.max_events = 20000
    settings = Settings(**{field.name: getattr(args, field.name) for field in fields(Settings)})
    settings.reference_args()  # validate baseline contents without opening devices
    if kind == "qc":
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
        points = [Point(position, float(tune)) for tune in values]
    else:
        points = [Point(args.position, float(args.tune))]
    if Path(args.output_dir).exists():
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
        if kind == "qc":
            from .qc import DISCOVERY_TOT_MARGIN
            report["qc"] = {"rows": [3, 2, 1, 0], "col": 15,
                            "y_limits_mm": [args.y_min, args.y_max], "scan_duration": args.scan_duration,
                            "scan_half_width_mm": 1.0, "step_mm": 0.1, "next_row_offset_mm": -1.3,
                            "initial_position": "measure each allowed pixel separately at current Y; require r3c15 highest mean TOT",
                            "discovery_tot_margin": DISCOVERY_TOT_MARGIN}
        print(json.dumps(report, indent=2))
        return 0
    if kind == "qc":
        from .qc import run_qc
        run_qc(settings, args.output_dir, tune=float(args.tune), y_min=args.y_min,
               y_max=args.y_max, scan_duration=args.scan_duration, analysis=not args.no_analysis)
        return 0
    run_scan(settings, points, args.output_dir, analysis=not args.no_analysis)
    return 0
