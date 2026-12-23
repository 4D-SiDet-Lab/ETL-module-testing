"""Scan orchestration; all point validation precedes opening devices."""

from dataclasses import asdict
import hashlib
from pathlib import Path
import time

from .acquisition import acquire
from .analysis import AnalysisPool
from .config import Point
from .output import write_json
from .session import HardwareSession


def run_scan(settings, points, directory, *, analysis=True,
             session_factory=HardwareSession, acquire_point=acquire, analysis_factory=AnalysisPool,
             on_point=None, check_external=lambda: None):
    points = [Point(point.position_mm, point.tune, point.z_mm) for point in points]
    if not points:
        raise ValueError("Scan has no points")
    # Also verify the baseline's structure and selected DAC before any device access.
    args = settings.reference_args()
    directory = Path(directory).resolve()
    directory.mkdir(parents=True, exist_ok=False)
    manifest = {"schema_version": 1, "complete": False, "settings": asdict(settings),
        "dac_config": args._dac_config, "analysis_enabled": analysis,
        "baseline_sha256": hashlib.sha256(Path(settings.baseline_yaml).read_bytes()).hexdigest(),
        "points": [{**asdict(point), "status": "pending"} for point in points]}
    write_json(directory / "scan.json", manifest)
    start = time.monotonic()
    jobs = analysis_factory(enabled=analysis)
    error = None
    try:
        with session_factory(settings) as session:
            manifest["hardware_setup_seconds"] = session.setup_seconds
            for index, point in enumerate(points):
                check_external()
                jobs.wait_for_capacity()
                point_dir = directory / (
                    f"point_{index:04d}_tune{point.tune:g}_r{settings.row}c{settings.col}_"
                    f"{point.position_mm:.9f}mm_selected")
                point_dir.mkdir(exist_ok=False)
                item = manifest["points"][index]
                item.update(status="preparing", directory=str(point_dir))
                write_json(directory / "scan.json", manifest)
                prepare_start = time.monotonic()
                state = session.prepare(point, point_dir)
                item.update(state=state, prepare_seconds=time.monotonic() - prepare_start,
                            status="acquiring")
                write_json(point_dir / "point.json", item)
                def check_analysis():
                    jobs.check()
                    check_external()
                result = acquire_point(session, settings, point_dir, check_external=check_analysis)
                item.update(status="acquired", quality_flagged=result["quality_flagged"],
                            event_count=result["final_status"]["event_cnt"])
                write_json(point_dir / "point.json", item)
                write_json(directory / "scan.json", manifest)
                if on_point is not None:
                    on_point(item)
                jobs.submit(point_dir, settings.row, settings.col)
                print(f"[SCAN] Point {index + 1}/{len(points)} acquired: {point_dir}", flush=True)
    except BaseException as exc:
        error = exc
    finally:
        # HardwareSession has stopped triggers and closed serial devices before this wait.
        try:
            jobs.close()
        except BaseException as exc:
            if error is None:
                error = exc
            else:
                error.add_note("Analysis cleanup: " + repr(exc))
        manifest.update(complete=error is None, wall_seconds=time.monotonic() - start,
                        error=repr(error) if error else None)
        write_json(directory / "scan.json", manifest)
    if error is not None:
        raise error
    return manifest
