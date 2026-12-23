"""Acquisition policy with explicit stopping, independent of hardware adapters."""

from collections import Counter
from dataclasses import asdict
from pathlib import Path
import time

import dy_laser_self_trigger_standalone_v12 as reference
from .output import OutputWorker, write_json


def acquire(session, settings, directory, *, check_external=lambda: None,
            writer_factory=OutputWorker, clock=time):
    """Event mode reaches its target or fails on timeout; duration mode uses a deadline.

    Count polling is decoupled from FIFO polling. Counts may overshoot the target;
    all queued/final-drain records are kept. Deadlines are checked between blocking
    hardware calls, as the reference FIFO API has no cancellation primitive.
    """
    directory = Path(directory)
    totals = Counter()
    hitmap = reference.empty_hitmap()
    bad_chunks = []
    monitors = []
    timings = Counter()
    empty_chunks = nonempty_chunks = chunk_index = 0
    start_status = final_status = None
    start_lost = final_lost = None
    reason = "error"
    primary_error = None
    cleanup_errors = []
    writer_metrics = {}
    wall_start = clock.monotonic()
    trigger_start = None
    trigger_seconds = 0.0
    writer = writer_factory(directory, settings)

    def read_and_record():
        nonlocal chunk_index, empty_chunks, nonempty_chunks
        start = clock.monotonic()
        summary, payload = session.read_chunk(chunk_index)
        timings["read_decode_seconds"] += clock.monotonic() - start
        chunk_index += 1
        if not summary["raw32_words"]:
            empty_chunks += 1
            return False
        nonempty_chunks += 1
        reference.add_chunk_totals(totals, summary)
        reference.add_hitmap(hitmap, summary["hitmap_16x16"])
        if summary["bad_chunk"]:
            bad_chunks.append(summary["chunk"])
        start = clock.monotonic()
        writer.submit(payload)
        timings["submit_seconds"] += clock.monotonic() - start
        if (nonempty_chunks >= 10 and not totals["data"]
                and not (totals["headers"] and totals["trailers"])):
            raise RuntimeError("FIFO words observed but no data or valid event framing decoded in ten nonempty chunks")
        return True

    try:
        session.reset()
        session.ensure_ready()
        start_status = session.status()
        start_lost = session.lost_words()
        # A late stale word can arrive during trigger-readiness/status queries.
        # HardwareSession can drain it with triggers verified stopped; adapters
        # without that operation retain the strict nonempty-FIFO rejection.
        settle = getattr(session, "settle_fifo", None)
        start_deadline = clock.monotonic() + 1.
        while start_status["rx_fifo"] != 0 and start_status["trig_enable"] == 0 and callable(settle):
            if clock.monotonic() >= start_deadline:
                raise TimeoutError("FIFO did not settle empty before enabling acquisition")
            settle()
            start_status = session.status()
        if start_status["rx_fifo"] != 0 or start_status["trig_enable"] != 0:
            raise RuntimeError("Run must start with triggers stopped and FIFO empty")
        trigger_start = clock.monotonic()
        session.start()
        deadline = trigger_start + (settings.duration if settings.duration is not None else settings.timeout)
        next_counter = trigger_start
        next_monitor = trigger_start + settings.monitor_interval
        next_read = trigger_start
        idle_interval = settings.read_interval
        events = 0
        while True:
            writer.check()
            check_external()
            now = clock.monotonic()
            if now >= next_counter or now >= deadline:
                start = clock.monotonic()
                events = (session.event_count() - start_status["event_cnt"]) % 2**32
                timings["counter_seconds"] += clock.monotonic() - start
                next_counter = clock.monotonic() + settings.counter_interval
            if settings.max_events is not None and events >= settings.max_events:
                reason = "event_target"
                break
            if clock.monotonic() >= deadline:
                reason = "duration" if settings.duration is not None else "timeout"
                break
            if now >= next_monitor:
                status = session.status()
                monitors.append({"elapsed_seconds": now - trigger_start, **status})
                print(f"[DAQ] {now-trigger_start:.1f}s events={events} "
                      f"hits={totals['selected_pixel_hits']} FIFO={status['rx_fifo']}", flush=True)
                next_monitor = now + settings.monitor_interval
            if now >= next_read:
                has_words = read_and_record()
                idle_interval = settings.read_interval if has_words else min(
                    settings.idle_max_interval, idle_interval * 2)
                next_read = clock.monotonic() + idle_interval
            wait = max(0, min(next_read, next_counter, deadline) - clock.monotonic())
            if wait:
                start = clock.monotonic()
                clock.sleep(wait)
                timings["sleep_seconds"] += clock.monotonic() - start
    except BaseException as exc:
        primary_error = exc
    finally:
        # Stop before waiting on disk output or analysis, including every error path.
        stopped = False
        try:
            session.stop()
            stopped = True
        except BaseException as exc:
            cleanup_errors.append(repr(exc))
        if trigger_start is not None:
            trigger_seconds = clock.monotonic() - trigger_start
        if stopped and trigger_start is not None:
            try:
                writer.check()
                read_and_record()
                # Trigger/data pipelines can deliver a final word after the first
                # drain. Require two empty readbacks, separated by a short wait.
                drain_deadline = clock.monotonic() + 1.0
                empty_checks = 0
                while empty_checks < 2:
                    if session.status()["rx_fifo"] == 0:
                        empty_checks += 1
                    else:
                        empty_checks = 0
                        writer.check()
                        read_and_record()
                    remaining = drain_deadline - clock.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("FIFO did not settle empty within one second after stopping triggers")
                    if empty_checks < 2:
                        clock.sleep(min(.005, remaining))
            except BaseException as exc:
                cleanup_errors.append("Final drain: " + repr(exc))
        try:
            final_status = session.status()
            final_lost = session.lost_words()
        except BaseException as exc:
            cleanup_errors.append("Final status: " + repr(exc))
        try:
            writer_metrics = writer.close()
        except BaseException as exc:
            cleanup_errors.append("Output close: " + repr(exc))

    lost_delta = None if start_lost is None or final_lost is None else (final_lost - start_lost) % 2**32
    if reason == "event_target" and not totals["selected_pixel_hits"]:
        cleanup_errors.append("Hardware event target reached without any selected-pixel hits")
    complete = (primary_error is None and not cleanup_errors and reason in ("event_target", "duration")
                and final_status is not None and final_status["rx_fifo"] == 0
                and final_status["trig_enable"] == 0 and lost_delta == 0)
    result = {
        "complete": complete, "stop_reason": reason,
        "error": repr(primary_error) if primary_error else None, "cleanup_errors": cleanup_errors,
        "wall_seconds": clock.monotonic() - wall_start, "trigger_seconds": trigger_seconds,
        "timings": dict(timings), "writer": writer_metrics,
        "start_status": start_status, "final_status": final_status, "lost_words_delta": lost_delta,
        "pre_run_discarded_raw32_words": getattr(session, "pre_run_discarded_raw32_words", 0),
        "totals": dict(totals), "hitmap_16x16": hitmap,
        "top_pixels": reference.top_hitmap_pixels(hitmap), "bad_chunks": bad_chunks,
        "quality_flagged": bool(bad_chunks or lost_delta),
        "empty_chunks": empty_chunks, "nonempty_chunks": nonempty_chunks,
        "monitor_snapshots": monitors,
        "output_files": {"events_root": str(directory / "events.root"),
                         "events_root_records": writer_metrics.get("records"),
                         "chunks_jsonl": str(directory / "chunks.jsonl")},
    }
    write_json(directory / "summary.json", {"version": "laser_daq_v1", "schema_version": 1,
                                            "settings": asdict(settings), "result": result})
    if primary_error is not None:
        if cleanup_errors:
            primary_error.add_note("Cleanup errors: " + repr(cleanup_errors))
        raise primary_error
    if not complete:
        raise RuntimeError(f"Acquisition incomplete ({reason}); see {directory / 'summary.json'}")
    return result
