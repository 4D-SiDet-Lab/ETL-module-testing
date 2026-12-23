"""One bounded worker owns all per-run output, including the ROOT file."""

import json
from pathlib import Path
from queue import Empty, Full, Queue
import threading
import time

import dy_laser_self_trigger_standalone_v12 as reference
from .root_writer import RootEventWriter


def write_json(path, value):
    """Publish a compact JSON document only after serialization succeeds."""
    path = Path(path)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w") as handle:
        json.dump(value, handle, separators=(",", ":"), default=str, allow_nan=False)
        handle.write("\n")
    temporary.replace(path)


class OutputWorker:
    """Payload ownership transfers on submit; callers must not mutate it afterward.

    Queue backpressure is bounded in time. Any worker error reaches the hardware
    owner; ROOT is only published as events.root after a successful final flush.
    """

    def __init__(self, directory, settings, writer_factory=None):
        self.directory, self.settings = Path(directory), settings
        self.queue = Queue(maxsize=settings.writer_queue_size)
        self.error = None
        self.closed = False
        self.close_error = None
        self.finish = threading.Event()
        self.ready = threading.Event()
        self.metrics = {"records": 0, "batches": 0, "write_seconds": 0.0,
                        "submit_wait_seconds": 0.0, "queue_high_water": 0}
        self.writer_factory = writer_factory or RootEventWriter
        self.thread = threading.Thread(target=self._run, name="laser-output", daemon=True)
        self.thread.start()
        while not self.ready.wait(0.05):
            self.check()
        self.check()

    def check(self):
        if self.error is not None:
            raise RuntimeError("Output worker failed; see chained exception") from self.error

    def _put(self, item):
        start = time.monotonic()
        while True:
            self.check()
            if not self.thread.is_alive():
                raise RuntimeError("Output worker stopped unexpectedly")
            try:
                self.queue.put(item, timeout=0.05)
                break
            except Full:
                if time.monotonic() - start >= self.settings.writer_queue_timeout:
                    raise TimeoutError("Output queue stayed full; stop acquisition to avoid data loss")
        self.metrics["submit_wait_seconds"] += time.monotonic() - start
        self.metrics["queue_high_water"] = max(self.metrics["queue_high_water"], self.queue.qsize())
        self.check()

    def submit(self, payload):
        if self.closed:
            raise RuntimeError("Output worker is closed")
        self._put(payload)

    def close(self):
        if self.close_error is not None:
            raise self.close_error
        if not self.closed:
            self.closed = True
            # A separate finish signal cannot be blocked by a full data queue.
            # The worker drains accepted payloads before observing an empty queue.
            self.finish.set()
            self.thread.join(timeout=self.settings.writer_queue_timeout + 30)
            if self.thread.is_alive():
                self.close_error = TimeoutError(
                    "Output worker did not finish; events.root was not confirmed complete")
                raise self.close_error
        self.check()
        return dict(self.metrics)

    def _run(self):
        writer = raw = chunks = None
        partial = self.directory / "events.partial.root"
        pending = []
        last_flush = time.monotonic()

        def flush():
            nonlocal last_flush
            if pending:
                start = time.monotonic()
                writer.extend(pending)
                self.metrics["write_seconds"] += time.monotonic() - start
                self.metrics["records"] += len(pending)
                self.metrics["batches"] += 1
                pending.clear()
            last_flush = time.monotonic()

        try:
            writer = self.writer_factory(partial, include_raw=self.settings.root_include_raw)
            chunks = (self.directory / "chunks.jsonl").open("w")
            if self.settings.save_raw_dat:
                raw = (self.directory / "raw32.dat").open("wb")
            self.ready.set()
            while True:
                try:
                    payload = self.queue.get(timeout=max(0.001, min(0.05,
                        self.settings.flush_interval - (time.monotonic() - last_flush))))
                except Empty:
                    if self.finish.is_set():
                        flush()
                        break
                    if time.monotonic() - last_flush >= self.settings.flush_interval:
                        flush()
                    continue
                start = time.monotonic()
                # Stream diagnostics, storing populated pixels instead of 256 mostly-zero cells.
                summary = dict(payload["summary"])
                hitmap = summary.pop("hitmap_16x16")
                summary["pixel_hits"] = reference.top_hitmap_pixels(hitmap, n=256)
                chunks.write(json.dumps(summary, separators=(",", ":")) + "\n")
                reference.save_chunk_payload(self.directory, payload)
                reference.append_raw_dat(raw, payload.get("raw32_for_dat"))
                self.metrics["write_seconds"] += time.monotonic() - start
                for record in payload["event_records"]:
                    pending.append(record)
                    if len(pending) >= self.settings.batch_records:
                        flush()
                if time.monotonic() - last_flush >= self.settings.flush_interval:
                    flush()
            # Duration-mode scans can legitimately have no hits; still publish a valid empty tree.
            if hasattr(writer, "tree_created") and not writer.tree_created:
                writer.file.mktree("Events", writer.branch_types)
            writer.close()
            writer = None
            if raw is not None:
                raw.close()
                raw = None
            chunks.close()
            chunks = None
            partial.replace(self.directory / "events.root")
        except BaseException as exc:
            self.error = exc
        finally:
            for resource in (writer, raw, chunks):
                if resource is not None:
                    try:
                        resource.close()
                    except BaseException as exc:
                        if self.error is None:
                            self.error = exc
            self.ready.set()
