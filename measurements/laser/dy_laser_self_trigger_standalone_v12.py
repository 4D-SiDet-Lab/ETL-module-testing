#!/usr/bin/env python3
import argparse
import gzip
import json
import pickle
import struct
import subprocess
import sys
import os
import time
from collections import Counter
from pathlib import Path
from motion_safety import positive_timeout, safe_position_mm


############## Main run sequence################
# 1. Configure stdout/stderr line buffering so DAQ logs are printed immediately

# 2. Parse command-line arguments and validate incompatible option combinations
#    - trigger link and uplink selection must be provided together
#    - burst mode is only allowed for all-pixel mode
#    - scan-hitmap mode is treated as a separate mode from burst mode

# 3. Create the output directory and attach a few runtime-only bookkeeping fields to args

# 4. Connect to the KCU, initialize the ReadoutBoard, and connect the selected module

# 5. Select the target ETROC from the module and confirm that it is connected

# 6. Configure the target laser pixel / pixel readout mode according to the run options

# 7. Set the L1A delay unless the user requested to skip that step

# 8. Configure the self-trigger path, including trigger link/uplink settings if provided

# 9. If requested, enable the staged all-pixel trigger after trigger lock is established

# 10. Create FIFO and DataFrame helpers for reading and decoding raw DAQ words

# 11. Run the selected acquisition mode:
#     - scan-hitmap mode: scan the requested row/column range and build a hitmap
#     - normal mode: acquire data from the configured pixel/readout setup

# 12. Collect the run result together with the arguments and trigger configuration

# 13. Write the full run summary to summary.json in the output directory

# 14. Print a compact summary: decoded totals, top pixels, final EVENT_CNT final FIFO occupancy, bad chunks, and summary path

# 15. Report success if decoded data was observed and the FIFO was fully drained. Otherwise print a warning to check the summary.


## message helpers
def banner(title):
    print("\n" + "=" * 80, flush=True)
    print(f"=== {title}", flush=True)
    print("=" * 80, flush=True)

def step(msg):
    print(f"[STEP] {msg}", flush=True)

def info(msg):
    print(f"[INFO] {msg}", flush=True)

def warn(msg):
    print(f"[WARN] {msg}", flush=True)

def rb_node(rb_num, name):
    return f"READOUT_BOARD_{rb_num}.{name}"

## KCU/RB access helpers
def read_node(kcu, rb_num, name):
    return kcu.read_node(rb_node(rb_num, name)).value()

def write_node(kcu, rb_num, name, value):
    kcu.write_node(rb_node(rb_num, name), value)

def pulse_node(kcu, rb_num, name, delay=0.01):
    write_node(kcu, rb_num, name, 1)
    time.sleep(delay)
    write_node(kcu, rb_num, name, 0)

## reset EVENT_CNT and value checker
def reset_event_counter(kcu, rb_num):
    step("Reset EVENT_CNT")
    pulse_node(kcu, rb_num, "EVENT_CNT_RESET")
    info(f"EVENT_CNT = {read_node(kcu, rb_num, 'EVENT_CNT')}")

## convert raw 32-bit FIFO words into 64-bit ETROC words
## FIFO readout return: 32-bit words
## ETROC data format decoded as: 64-bit words
def merge_words(raw32, order="high-low"):
    words = list(raw32)
    if len(words) % 2:
        warn(f"Odd number of raw32 words ({len(words)}); dropping the last partial word")
        words = words[:-1]

    merged = []
    for i in range(0, len(words), 2):
        a = int(words[i]) & 0xFFFFFFFF
        b = int(words[i + 1]) & 0xFFFFFFFF
        if order == "high-low":
            merged.append((a << 32) | b)
        elif order == "low-high":
            merged.append((b << 32) | a)
        else:
            raise ValueError(f"Unknown merge order: {order}")
    return merged

## extract the payload from a decoded ETROC frame because of the decoder output format
def frame_payload(frame):
    if isinstance(frame, tuple) and len(frame) >= 2:
        return frame[1]
    return frame

## Classify a decoded ETROC frame as header, data, trailer, or unknown
## Check tag (tuples) or key (dict)
def classify_frame(frame):
    if isinstance(frame, tuple) and len(frame) >= 2:
        tag = str(frame[0]).strip().lower()
        if tag == "header":
            return "header"
        if tag == "data":
            return "data"
        if tag == "trailer":
            return "trailer"
        if tag == "filler":
            return "filler"
        return "unknown"

    if not isinstance(frame, dict):
        return "unknown"

    candidates = [
        frame.get("type"),
        frame.get("frame_type"),
        frame.get("data_type"),
        frame.get("name"),
    ]
    text = " ".join(str(x).lower() for x in candidates if x is not None)

    if "header" in text:
        return "header"
    if "trailer" in text:
        return "trailer"
    if "data" in text:
        return "data"
    if "filler" in text:
        return "filler"

    if "row" in frame and "col" in frame:
        return "data"
    return "unknown"

## Check whether a decoded frame corresponds to the selected target pixel
def is_selected_hit(frame, row, col):
    frame = frame_payload(frame)
    if not isinstance(frame, dict):
        return False
    frame_row = frame.get("row", frame.get("row_id"))
    frame_col = frame.get("col", frame.get("col_id"))
    return frame_row == row and frame_col == col

## Extract a valid pixel coordinate from a decoded hit frame
## Returns (row, col) only if the frame contains integer row/col values
def hit_pixel(frame):
    frame = frame_payload(frame)
    if not isinstance(frame, dict):
        return None
    row = frame.get("row", frame.get("row_id"))
    col = frame.get("col", frame.get("col_id"))
    if not isinstance(row, int) or not isinstance(col, int):
        return None
    if not (0 <= row < 16 and 0 <= col < 16):
        return None
    return row, col

## Create an empty 16x16 hitmap initialized to zero
def empty_hitmap():
    return [[0 for _ in range(16)] for _ in range(16)]

## Build a 16x16 hitmap from decoded frames
def hitmap_from_frames(frames):
    hitmap = empty_hitmap()
    for frame in frames:
        pixel = hit_pixel(frame)
        if pixel is None:
            continue
        row, col = pixel
        hitmap[row][col] += 1
    return hitmap

##  Add the hit counts from one 16x16 hitmap into another
def add_hitmap(dest, src):
    for row in range(16):
        for col in range(16):
            dest[row][col] += src[row][col]

## Return the top n pixels with nonzero hit counts, sorted by count
def top_hitmap_pixels(hitmap, n=10):
    pixels = []
    for row in range(16):
        for col in range(16):
            count = hitmap[row][col]
            if count:
                pixels.append({"row": row, "col": col, "count": count})
    return sorted(pixels, key=lambda item: item["count"], reverse=True)[:n]

## Parse a row/col selection string into a list of pixel indices
def parse_index_range(text, name):
    if ":" in text:
        parts = text.split(":")
        if len(parts) != 2:
            raise ValueError(f"{name} range must look like start:stop")
        start = int(parts[0])
        stop = int(parts[1])
        values = list(range(start, stop))
    elif "," in text:
        values = [int(item) for item in text.split(",") if item.strip()]
    else:
        values = [int(text)]

    bad = [value for value in values if value < 0 or value > 15]
    if bad:
        raise ValueError(f"{name} values must be in [0, 15], got {bad}")
    if not values:
        raise ValueError(f"{name} produced no values")
    return values

## Extract numeric values for the given key and return their min/max range
def numeric_range(frames, key):
    normalized = []
    for frame in frames:
        normalized.append(frame_payload(frame))
    frames = normalized
    vals = [f.get(key) for f in frames if isinstance(f, dict) and isinstance(f.get(key), (int, float))]
    if not vals:
        return None
    return {"min": min(vals), "max": max(vals)}

## Collect numeric values for the given key from all frame payloads
def numeric_values(frames, key):
    vals = []
    for frame in frames:
        frame = frame_payload(frame)
        if isinstance(frame, dict) and isinstance(frame.get(key), (int, float)):
            vals.append(frame.get(key))
    return vals

## Count how often each numeric field value appears, sorted by count
def numeric_value_counts(frames, key):
    counts = Counter(numeric_values(frames, key))
    return [
        {"value": value, "count": count}
        for value, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
    ]


# Baseline DAC / pixel threshold helpers
def find_16x16_numeric_grid(obj):
    """Find a 16x16 numeric DAC-like grid inside a YAML-loaded object."""
    if isinstance(obj, list) and len(obj) == 16:
        ok = True
        grid = []
        for row in obj:
            if not isinstance(row, list) or len(row) != 16:
                ok = False
                break
            if not all(isinstance(value, (int, float)) for value in row):
                ok = False
                break
            grid.append([int(value) for value in row])
        if ok:
            return grid

    if isinstance(obj, dict):
        preferred_keys = [
            "dac", "DAC", "dac_map", "DAC_map", "baseline", "baseline_dac",
            "threshold", "thresholds", "pixel_thresholds", "pixel_dac",
        ]
        for key in preferred_keys:
            if key in obj:
                found = find_16x16_numeric_grid(obj[key])
                if found is not None:
                    return found
        for value in obj.values():
            found = find_16x16_numeric_grid(value)
            if found is not None:
                return found
    return None


def find_pixel_dac_table(obj):
    """Find row/col/DAC entries inside a YAML-loaded object and convert them to a 16x16 map."""
    rows = []
    if isinstance(obj, list):
        rows.extend(obj)
    elif isinstance(obj, dict):
        for value in obj.values():
            found = find_pixel_dac_table(value)
            if found is not None:
                return found
        return None
    else:
        return None

    grid = [[None for _ in range(16)] for _ in range(16)]
    nfilled = 0
    for item in rows:
        if not isinstance(item, dict):
            continue
        row = item.get("row", item.get("row_id", item.get("r")))
        col = item.get("col", item.get("col_id", item.get("c")))
        dac = None
        for key in ("dac", "DAC", "baseline", "baseline_dac", "threshold", "pixel_dac"):
            if key in item:
                dac = item[key]
                break
        if isinstance(row, int) and isinstance(col, int) and isinstance(dac, (int, float)):
            if 0 <= row < 16 and 0 <= col < 16:
                grid[row][col] = int(dac)
                nfilled += 1

    if nfilled == 256:
        return grid
    return None


def load_baseline_dac_map(path):
    """Load a per-pixel baseline DAC map from YAML."""
    if path is None:
        return None
    try:
        import yaml
    except ImportError as exc:
        raise RuntimeError("PyYAML is required for --baseline-yaml") from exc

    yaml_path = Path(path).expanduser().resolve()
    with open(yaml_path) as handle:
        data = yaml.safe_load(handle)

    grid = find_16x16_numeric_grid(data)
    if grid is None:
        grid = find_pixel_dac_table(data)
    if grid is None:
        raise ValueError(
            f"Could not find a 16x16 DAC map or row/col/DAC table in {yaml_path}"
        )
    return grid


def clip_dac(value, dac_min, dac_max):
    return max(dac_min, min(dac_max, int(value)))


def pixel_dac_value(row, col, args, baseline_map=None):
    if args.dac_mode == "fixed":
        return clip_dac(args.dac, args.dac_min, args.dac_max)
    if args.dac_mode == "baseline-offset":
        if baseline_map is None:
            raise ValueError("--dac-mode baseline-offset requires --baseline-yaml")
        return clip_dac(baseline_map[row][col] + args.dac_offset, args.dac_min, args.dac_max)
    raise ValueError(f"Unknown DAC mode: {args.dac_mode}")


def build_applied_dac_map(args, baseline_map=None):
    return [
        [pixel_dac_value(row, col, args, baseline_map) for col in range(16)]
        for row in range(16)
    ]


def write_dac_map(etroc, dac_map, rows=None, cols=None):
    rows = range(16) if rows is None else rows
    cols = range(16) if cols is None else cols
    for row in rows:
        for col in cols:
            etroc.wr_reg("DAC", int(dac_map[row][col]), row=row, col=col)


def dac_config_summary(args):
    return {
        "dac_mode": args.dac_mode,
        "fixed_dac": args.dac,
        "baseline_yaml": str(Path(args.baseline_yaml).expanduser().resolve()) if args.baseline_yaml else None,
        "dac_offset": args.dac_offset,
        "dac_min": args.dac_min,
        "dac_max": args.dac_max,
        "selected_row": args.row,
        "selected_col": args.col,
        "selected_pixel_dac": pixel_dac_value(args.row, args.col, args, args._baseline_dac_map),
        "applied_dac_map_16x16": args._applied_dac_map,
    }


# Event-level decoded-data helpers
def get_payload_value(payload, keys, default=None):
    if not isinstance(payload, dict):
        return default
    for key in keys:
        if key in payload and payload[key] is not None:
            return payload[key]
    return default


def append_scalar_if_present(target_list, payload, keys):
    value = get_payload_value(payload, keys)
    if isinstance(value, (int, float)):
        target_list.append(int(value))


def empty_event_record(event_idx, chunk_idx):
    return {
        "event": int(event_idx),
        "chunk": int(chunk_idx),
        "l1counter": -1,
        "nheaders": 0,
        "ntrailers": 0,
        "row": [],
        "col": [],
        "tot_code": [],
        "toa_code": [],
        "cal_code": [],
        "elink": [],
        "raw": [],
        "crc": [],
        "chipid": [],
        "bcid": [],
        "counter_a": [],
        "nhits": 0,
        "nhits_trail": -1,
        "selected_pixel_hit": 0,
        "unknown_raw": [],
    }


def add_common_frame_info(record, payload, raw_word=None):
    if raw_word is not None:
        record["raw"].append(int(raw_word) & 0xFFFFFFFFFFFFFFFF)
    append_scalar_if_present(record["elink"], payload, ("elink", "eLink", "link"))
    append_scalar_if_present(record["crc"], payload, ("crc", "CRC"))
    append_scalar_if_present(record["bcid"], payload, ("bcid", "BCID"))
    append_scalar_if_present(record["counter_a"], payload, ("counter_a", "counterA", "counter"))


def fill_header_info(record, payload):
    record["nheaders"] += 1
    l1counter = get_payload_value(payload, ("l1counter", "l1_counter", "L1Counter", "l1Counter"))
    if isinstance(l1counter, (int, float)):
        record["l1counter"] = int(l1counter)


def fill_data_info(record, payload, args):
    row = get_payload_value(payload, ("row", "row_id"))
    col = get_payload_value(payload, ("col", "col_id"))
    if isinstance(row, int):
        record["row"].append(row)
    if isinstance(col, int):
        record["col"].append(col)
    append_scalar_if_present(record["tot_code"], payload, ("tot_code", "tot", "ToT", "TOT"))
    append_scalar_if_present(record["toa_code"], payload, ("toa_code", "toa", "ToA", "TOA"))
    append_scalar_if_present(record["cal_code"], payload, ("cal_code", "cal", "CAL"))
    append_scalar_if_present(record["chipid"], payload, ("chipid", "chip_id", "chipID"))
    if row == args.row and col == args.col:
        record["selected_pixel_hit"] = 1


def fill_trailer_info(record, payload):
    record["ntrailers"] += 1
    nhits_trail = get_payload_value(payload, ("nhits_trail", "nhits", "n_hits", "hits"))
    if isinstance(nhits_trail, (int, float)):
        record["nhits_trail"] = int(nhits_trail)


def finalize_event_record(record):
    record["nhits"] = len(record["row"])
    return record


def event_is_nonempty(record):
    return bool(
        record["nheaders"]
        or record["ntrailers"]
        or record["row"]
        or record["raw"]
        or record["unknown_raw"]
    )


def build_event_records(decoded, decoded_words, raw32, chunk_idx, args):
    """
    Convert decoded DataFrame frames into previous-JSON-like event records.

    The grouping is intentionally conservative: an event starts at the first header,
    collects data frames, and closes when trailer count catches up to header count.
    """
    records = []
    current = None
    last_kind = None

    for idx, frame in enumerate(decoded):
        kind = classify_frame(frame)
        payload = frame_payload(frame)
        raw_word = decoded_words[idx] if idx < len(decoded_words) else None

        if kind == "header":
            l1counter = get_payload_value(payload, ("l1counter", "l1_counter", "L1Counter", "l1Counter"))
            starts_new_event = (
                current is not None
                and isinstance(l1counter, (int, float))
                and current.get("l1counter", -1) >= 0
                and int(l1counter) != current["l1counter"]
            )
            if starts_new_event and event_is_nonempty(current):
                records.append(finalize_event_record(current))
                current = None
            if current is None:
                current = empty_event_record(args._event_index, chunk_idx)
                args._event_index += 1
            fill_header_info(current, payload)
            add_common_frame_info(current, payload, raw_word)
            last_kind = kind
            continue

        if kind == "data":
            if current is None:
                last_kind = kind
                continue
            fill_data_info(current, payload, args)
            add_common_frame_info(current, payload, raw_word)
            last_kind = kind
            continue

        if kind == "trailer":
            if last_kind == "trailer":
                last_kind = kind
                continue
            if current is None:
                last_kind = kind
                continue
            fill_trailer_info(current, payload)
            add_common_frame_info(current, payload, raw_word)
            if current["nheaders"] > 0 and current["ntrailers"] >= current["nheaders"]:
                records.append(finalize_event_record(current))
                current = None
            last_kind = kind
            continue

        if raw_word is not None:
            if current is None:
                current = empty_event_record(args._event_index, chunk_idx)
                args._event_index += 1
            current["unknown_raw"].append(int(raw_word) & 0xFFFFFFFFFFFFFFFF)
        last_kind = kind

    if current is not None and event_is_nonempty(current):
        records.append(finalize_event_record(current))

    return records


def json_ready_event_record(record):
    out = dict(record)
    out["raw"] = [hex(value) for value in record.get("raw", [])]
    out["unknown_raw"] = [hex(value) for value in record.get("unknown_raw", [])]
    return out


# Output writer helpers
def root_branch_types(include_raw=False):
    import numpy as np

    branch_types = {
        "event": np.int32,
        "chunk": np.int32,
        "l1counter": np.int32,
        "nheaders": np.int32,
        "ntrailers": np.int32,
        "nhits": np.int32,
        "nhits_trail": np.int32,
        "selected_pixel_hit": np.int32,
        "row": "var * int32",
        "col": "var * int32",
        "tot_code": "var * int32",
        "toa_code": "var * int32",
        "cal_code": "var * int32",
        "elink": "var * int32",
        "crc": "var * int32",
        "chipid": "var * int32",
        "bcid": "var * int32",
        "counter_a": "var * int32",
        "unknown_raw": "var * uint64",
    }
    if include_raw:
        branch_types["raw"] = "var * uint64"
    return branch_types


def records_to_root_arrays(records, include_raw=False):
    import awkward as ak
    import numpy as np

    arrays = {}
    scalar_defaults = {
        "event": -1,
        "chunk": -1,
        "l1counter": -1,
        "nheaders": 0,
        "ntrailers": 0,
        "nhits": 0,
        "nhits_trail": -1,
        "selected_pixel_hit": 0,
    }
    for key, default in scalar_defaults.items():
        arrays[key] = np.asarray(
            [int(record.get(key, default)) for record in records],
            dtype=np.int32,
        )

    vector_dtypes = {
        "row": np.int32,
        "col": np.int32,
        "tot_code": np.int32,
        "toa_code": np.int32,
        "cal_code": np.int32,
        "elink": np.int32,
        "crc": np.int32,
        "chipid": np.int32,
        "bcid": np.int32,
        "counter_a": np.int32,
        "unknown_raw": np.uint64,
    }
    if include_raw:
        vector_dtypes["raw"] = np.uint64

    for key, dtype in vector_dtypes.items():
        arrays[key] = ak.Array([
            np.asarray(record.get(key, []), dtype=dtype)
            for record in records
        ])
    return arrays


class RootEventWriter:
    def __init__(self, path, include_raw=False, enabled=True):
        self.path = Path(path)
        self.include_raw = include_raw
        self.enabled = enabled
        self.file = None
        self.tree = None
        self.tree_created = False
        self.n_records = 0
        if not enabled:
            return
        try:
            import awkward  # noqa: F401
            import numpy  # noqa: F401
            import uproot
        except ImportError as exc:
            raise RuntimeError("Saving ROOT output requires uproot, awkward, and numpy") from exc
        self.uproot = uproot
        self.file = uproot.recreate(self.path)
        self.branch_types = root_branch_types(include_raw=self.include_raw)

    def extend(self, records):
        if not self.enabled or not records:
            return
        arrays = records_to_root_arrays(records, include_raw=self.include_raw)
        if not self.tree_created:
            # Use an explicit TTree schema.  Avoid implicit tree creation from arrays:
            # recent uproot versions may interpret jagged awkward arrays as RNTuple data,
            # which can fail for some var-length integer branches.
            self.file.mktree("Events", self.branch_types)
            self.tree = self.file["Events"]
            self.tree_created = True
        self.tree.extend(arrays)
        self.n_records += len(records)

    def close(self):
        if self.file is not None:
            self.file.close()


class EventJsonGzWriter:
    def __init__(self, path, enabled=False):
        self.path = Path(path)
        self.enabled = enabled
        self.handle = None
        self.n_records = 0
        if enabled:
            self.handle = gzip.open(self.path, "wt")

    def extend(self, records):
        if not self.enabled or not records:
            return
        for record in records:
            self.handle.write(json.dumps(json_ready_event_record(record), default=str) + "\n")
            self.n_records += 1

    def close(self):
        if self.handle is not None:
            self.handle.close()


def open_raw_dat(path, enabled=False):
    if not enabled:
        return None
    return open(path, "ab")


def append_raw_dat(handle, raw32):
    if handle is None or not raw32:
        return
    for word in raw32:
        handle.write(struct.pack("<I", int(word) & 0xFFFFFFFF))


def open_event_outputs(output_dir, args):
    writers = {
        "root": RootEventWriter(output_dir / "events.root", include_raw=args.root_include_raw, enabled=args.save_root),
        "json_gz": EventJsonGzWriter(output_dir / "events.json.gz", enabled=args.save_events_json_gz),
        "raw_dat": open_raw_dat(output_dir / "raw32.dat", enabled=args.save_raw_dat),
    }
    return writers


def write_event_outputs(writers, payload):
    records = payload.get("event_records", [])
    writers["root"].extend(records)
    writers["json_gz"].extend(records)
    append_raw_dat(writers["raw_dat"], payload.get("raw32_for_dat"))


def close_event_outputs(writers):
    writers["root"].close()
    writers["json_gz"].close()
    if writers["raw_dat"] is not None:
        writers["raw_dat"].close()


def output_files_summary(output_dir, args, writers):
    return {
        "summary_json": str(output_dir / "summary.json"),
        "events_root": str(output_dir / "events.root") if args.save_root else None,
        "events_root_records": writers["root"].n_records if args.save_root else 0,
        "events_root_include_raw": args.root_include_raw,
        "events_json_gz": str(output_dir / "events.json.gz") if args.save_events_json_gz else None,
        "events_json_gz_records": writers["json_gz"].n_records if args.save_events_json_gz else 0,
        "raw_dat": str(output_dir / "raw32.dat") if args.save_raw_dat else None,
        "raw_dat_format": "uint32 little-endian binary" if args.save_raw_dat else None,
    }

## Decode raw readout words into frame objects
def decode_words(df, words):
    decoded = []
    for word in words:
        decoded.append(df.read(word))
    return decoded

## Read FIFO words with the requested dispatch setting
def read_fifo_words(fifo, args):
    try:
        return fifo.read(dispatch=args.fifo_dispatch)
    except TypeError:
        if args.fifo_dispatch:
            return fifo.read(dispatch=True)
        raise

## Prepare raw FIFO words for decoding according to the selected decode mode
def words_for_decode(raw32, mode):
    if mode == "merge-high-low":
        return merge_words(raw32, order="high-low")
    if mode == "merge-low-high":
        return merge_words(raw32, order="low-high")
    if mode == "direct":
        return [int(word) for word in raw32]
    raise ValueError(f"Unknown decode mode: {mode}")

def count_frames_dumper_style(decoded):
    counts = Counter()
    last_kind = None
    for frame in decoded:
        kind = classify_frame(frame)
        if kind == "trailer" and last_kind == "trailer":
            counts["filler"] += 1
        else:
            counts[kind] += 1
        last_kind = kind
    return counts


## Summarize decoded FIFO frames into frame counts, selected-pixel hits, TOA/TOT/CAL distributions, and a 16x16 pixel hitmap
def summarize_decoded(decoded, row, col):
    counts = count_frames_dumper_style(decoded)
    selected_hits = sum(1 for frame in decoded if is_selected_hit(frame, row, col))
    data_frames = [f for f in decoded if classify_frame(f) == "data"]
    hitmap = hitmap_from_frames(data_frames)
    return {
        "decoded_entries": len(decoded),
        "headers": counts["header"],
        "data": counts["data"],
        "trailers": counts["trailer"],
        "filler": counts["filler"],
        "unknown": counts["unknown"],
        "selected_pixel_hits": selected_hits,
        "toa": numeric_range(data_frames, "toa"),
        "tot": numeric_range(data_frames, "tot"),
        "cal": numeric_range(data_frames, "cal"),
        "toa_codes": numeric_values(data_frames, "toa"),
        "tot_codes": numeric_values(data_frames, "tot"),
        "cal_codes": numeric_values(data_frames, "cal"),
        "toa_code_counts": numeric_value_counts(data_frames, "toa"),
        "tot_code_counts": numeric_value_counts(data_frames, "tot"),
        "cal_code_counts": numeric_value_counts(data_frames, "cal"),
        "hitmap_16x16": hitmap,
        "top_pixels": top_hitmap_pixels(hitmap),
    }

## Prefer balanced event structure first, then higher data/target-hit count and fewer unknown decoded words
def decode_score(summary):
    balanced = (
        summary["headers"] > 0
        and summary["headers"] == summary["data"]
        and summary["data"] == summary["trailers"]
    )
    return (
        1000000 if balanced else 0,
        summary["data"],
        summary["selected_pixel_hits"],
        -summary["unknown"],
    )

## Create a compact, JSON-friendly preview of a decoded frame for debugging
def preview_frame(frame, max_chars=500):
    preview = {
        "python_type": type(frame).__name__,
        "repr": repr(frame)[:max_chars],
    }
    if isinstance(frame, dict):
        preview["keys"] = list(frame.keys())
        preview["dict"] = {str(k): repr(v)[:max_chars] for k, v in frame.items()}
    return preview

## Return a short 64-bit hex preview of raw words for debugging
def hex_preview(words, limit=32):
    return [hex(int(word) & 0xFFFFFFFFFFFFFFFF) for word in words[:limit]]

## Save raw FIFO words and candidate decode summaries for later debugging
def save_decode_probe(output_dir, chunk_idx, raw32, candidates, args):
    pkl_path = output_dir / f"decode_probe_chunk_{chunk_idx:04d}.pkl"
    json_path = output_dir / f"decode_probe_chunk_{chunk_idx:04d}.json"
    payload = {
        "chunk": chunk_idx,
        "fifo_dispatch": args.fifo_dispatch,
        "raw32": raw32,
        "raw32_preview_hex": hex_preview(raw32),
        "candidates": candidates,
    }
    with open(pkl_path, "wb") as handle:
        pickle.dump(payload, handle)
    with open(json_path, "w") as handle:
        json.dump(payload, handle, indent=2, default=str)
    warn(f"Saved decode probe with raw FIFO words: {pkl_path}")
    warn(f"Saved readable decode probe: {json_path}")

## Decode one FIFO chunk using the requested mode, or auto-select the most plausible word layout from candidate modes using decoded-frame summaries
def decode_fifo_words(raw32, df, args, chunk_idx, output_dir):
    requested = args.decode_mode
    if requested == "legacy":
        requested = f"merge-{args.merge_order}"

    if requested != "auto":
        decode_words_in = words_for_decode(raw32, requested)
        decoded = decode_words(df, decode_words_in)
        summary = summarize_decoded(decoded, args.row, args.col)
        return requested, decode_words_in, decoded, summary

    # In auto mode, try the preferred merge order, the opposite merge order, and direct 32-bit decoding as candidates
    candidate_modes = [
        f"merge-{args.merge_order}",
        "merge-high-low" if args.merge_order == "low-high" else "merge-low-high",
        "direct",
    ]
    candidates = []
    for mode in candidate_modes:
        decode_words_in = words_for_decode(raw32, mode)
        decoded = decode_words(df, decode_words_in)
        summary = summarize_decoded(decoded, args.row, args.col)
        candidates.append(
            {
                "mode": mode,
                "decode_words": decode_words_in,
                "decoded": decoded,
                "summary": summary,
                "score": decode_score(summary),
            }
        )

    # Pick the candidate with the best event-structure/data-hit score
    best = max(candidates, key=lambda item: item["score"])

    # Build a compact diagnostic summary for optional debug output
    probe_summaries = []
    for item in candidates:
        probe_summaries.append(
            {
                "mode": item["mode"],
                **item["summary"],
                "score": item["score"],
                "decode_words_preview_hex": hex_preview(item["decode_words"]),
                "decoded_preview": [
                    preview_frame(frame)
                    for frame in item["decoded"][: args.probe_decoded_preview]
                ],
            }
        )

    # Save one failed-auto-decode probe so the raw words can be inspected offlin
    if best["summary"]["data"] > 0:
        args.decode_mode = best["mode"]
        info(f"Auto decode selected {best['mode']} from chunk {chunk_idx}: {best['summary']}")
    elif raw32 and args.save_decode_probe and not args._decode_probe_saved:
        save_decode_probe(output_dir, chunk_idx, raw32, probe_summaries, args)
        args._decode_probe_saved = True
        warn(f"Auto decode could not identify ETROC frames in chunk {chunk_idx}: {probe_summaries}")

    return best["mode"], best["decode_words"], best["decoded"], best["summary"]

## Read one FIFO chunk, optionally decode it online, and return its summary plus any raw/decoded payload requested for saving
def read_fifo_chunk(fifo, df, args, chunk_idx, decode_online=True):
    raw32 = read_fifo_words(fifo, args)
    decode_mode = None
    decoded_words = []
    decoded = []
    decoded_summary = summarize_decoded(decoded, args.row, args.col)
    event_records = []
    if decode_online and raw32:
        decode_mode, decoded_words, decoded, decoded_summary = decode_fifo_words(
            raw32=raw32,
            df=df,
            args=args,
            chunk_idx=chunk_idx,
            output_dir=args._output_dir,
        )
        event_records = build_event_records(decoded, decoded_words, raw32, chunk_idx, args)

    summary = {
        "chunk": chunk_idx,
        "fifo_dispatch": args.fifo_dispatch,
        "raw32_words": len(raw32),
        "decoded_words": len(decoded_words),
        "decode_mode": decode_mode,
        **decoded_summary,
    }

    # Flag chunks with inconsistent frame counts or unexpected selected-pixel content
    bad = False
    if decode_online and len(decoded) > 0:
        bad = summary["headers"] != summary["trailers"]
        if args.pixel_mode == "selected":
            bad = bad or summary["headers"] != summary["data"]
            bad = bad or summary["selected_pixel_hits"] != summary["data"]
    summary["bad_chunk"] = bad

    # Keep large raw/decoded payloads only when explicitly requested or needed for debugging
    payload = {
        "summary": summary,
        "event_records": event_records,
        "raw32": raw32 if args.save_raw else None,
        "raw32_for_dat": raw32 if args.save_raw_dat else None,
        "decoded_words": decoded_words if args.save_raw else None,
        "decoded": decoded if args.save_decoded or bad else None,
    }
    return summary, payload

## Collect and print the current trigger and FIFO status registers
def daq_status(kcu, rb_num):
    return {
        "trig_enable": read_node(kcu, rb_num, "TRIG_ENABLE"),
        "trig_locked": read_node(kcu, rb_num, "TRIG_LOCKED"),
        "trig_elink_enable": read_node(kcu, rb_num, "TRIG_ELINK_ENABLE"),
        "trig_uplink_sel": read_node(kcu, rb_num, "TRIG_UPLINK_SEL"),
        "event_cnt": read_node(kcu, rb_num, "EVENT_CNT"),
        "rx_fifo": read_node(kcu, rb_num, "RX_FIFO_OCCUPANCY"),
    }

def print_daq_status(label, status):
    info(
        f"{label}: "
        f"TRIG_ENABLE={status['trig_enable']} "
        f"TRIG_LOCKED={status['trig_locked']} "
        f"TRIG_ELINK_ENABLE={status['trig_elink_enable']} "
        f"TRIG_UPLINK_SEL={status['trig_uplink_sel']} "
        f"EVENT_CNT={status['event_cnt']} "
        f"RX_FIFO={status['rx_fifo']}"
    )

## Close broadcast-opened pixel trigger paths when all-pixel or scan modes finish
def close_all_pixel_trigger(etroc, args, reason):
    if args.pixel_mode != "all" and not args.scan_hitmap:
        return
    step(f"Close all-pixel trigger paths ({reason})")
    etroc.wr_reg("disTrigPath", 1, broadcast=True)

## Briefly gate all-pixel triggering, then capture DAQ status before FIFO read
def do_all_pixel_burst(etroc, kcu, rb_num, args, chunk_idx):
    if not (args.burst_mode and args.pixel_mode == "all"):
        return None

    step(
        f"BURST {chunk_idx:04d}: open all-pixel trigger for "
        f"{args.burst_width:.6f}s"
    )
    etroc.wr_reg("disTrigPath", 0, broadcast=True)
    time.sleep(args.burst_width)

    etroc.wr_reg("disTrigPath", 1, broadcast=True)
    if args.post_burst_wait > 0:
        time.sleep(args.post_burst_wait)

    status = daq_status(kcu, rb_num)
    print_daq_status(f"BURST {chunk_idx:04d} before FIFO read", status)
    return status

## Save and print per-chunk raw/decoded payloads only when requested or needed for debugging
def save_chunk_payload(output_dir, payload):
    summary = payload["summary"]
    chunk_idx = summary["chunk"]
    should_save = payload["raw32"] is not None or payload["decoded"] is not None
    if not should_save:
        return

    suffix = "_BAD" if summary["bad_chunk"] else ""
    path = output_dir / f"chunk_{chunk_idx:04d}{suffix}.pkl"
    with open(path, "wb") as handle:
        pickle.dump(payload, handle)

def print_chunk(summary, force=False, print_every=1):
    if not force and print_every > 0 and summary["chunk"] % print_every != 0:
        return
    if not force and print_every <= 0:
        return
    print(
        f"[CHUNK {summary['chunk']:04d}] "
        f"raw32={summary['raw32_words']} "
        f"decode_words={summary['decoded_words']} "
        f"mode={summary['decode_mode']} "
        f"header={summary['headers']} "
        f"data={summary['data']} "
        f"trailer={summary['trailers']} "
        f"selected={summary['selected_pixel_hits']} "
        f"bad={summary['bad_chunk']}",
        flush=True,
    )

## Accumulate this chunk's word/frame counts into the run-level totals
def add_chunk_totals(totals, summary):
    for key in (
        "raw32_words",
        "decoded_words",
        "headers",
        "data",
        "trailers",
        "selected_pixel_hits",
        "unknown",
    ):
        totals[key] += summary.get(key, 0)

## Return the current progress toward the requested event target
## The target can be based on the hardware EVENT_CNT increase or on decoded FIFO contents, depending on --event-target-source
def event_target_value(kcu, rb_num, totals, start_event_cnt, args):
    if args.event_target_source == "event_cnt":
        return read_node(kcu, rb_num, "EVENT_CNT") - start_event_cnt
    if args.event_target_source == "selected":
        return totals["selected_pixel_hits"]
    if args.event_target_source == "headers":
        return totals["headers"]
    if args.event_target_source == "data":
        return totals["data"]
    raise ValueError(f"Unknown event target source: {args.event_target_source}")

## Check that the configured trigger link is locked and enabled in the RB/KCU status registers; raise or warn on timeout depending on required
def wait_for_trigger_ready(
    kcu,
    rb_num,
    link,
    elink_enable,
    timeout=10.0,
    poll_interval=0.5,
    required=True,
):
    required_bit = 1 << link
    deadline = time.time() + timeout

    while True:
        status = {
            "trig_locked": read_node(kcu, rb_num, "TRIG_LOCKED"),
            "trig_elink_enable": read_node(kcu, rb_num, "TRIG_ELINK_ENABLE"),
            "trig_uplink_sel": read_node(kcu, rb_num, "TRIG_UPLINK_SEL"),
            "trig_enable": read_node(kcu, rb_num, "TRIG_ENABLE"),
            "event_cnt": read_node(kcu, rb_num, "EVENT_CNT"),
            "rx_fifo": read_node(kcu, rb_num, "RX_FIFO_OCCUPANCY"),
        }
        locked_ok = bool(status["trig_locked"] & required_bit)
        enabled_ok = bool(status["trig_elink_enable"] & required_bit)
        if locked_ok and enabled_ok:
            info(
                "Trigger ready: "
                f"TRIG_LOCKED={status['trig_locked']} "
                f"TRIG_ELINK_ENABLE={status['trig_elink_enable']} "
                f"required_bit={required_bit}"
            )
            return status

        if time.time() >= deadline:
            msg = (
                "Trigger is not ready: "
                f"TRIG_LOCKED={status['trig_locked']} "
                f"TRIG_ELINK_ENABLE={status['trig_elink_enable']} "
                f"required_bit={required_bit}"
            )
            if required:
                raise RuntimeError(msg)
            warn(msg)
            return status

        warn(
            "Waiting for trigger ready: "
            f"TRIG_LOCKED={status['trig_locked']} "
            f"TRIG_ELINK_ENABLE={status['trig_elink_enable']} "
            f"required_bit={required_bit}"
        )
        time.sleep(poll_interval)

## Monitoring helpers
def format_seconds(seconds):
    seconds = max(0, int(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours:d}h{minutes:02d}m{secs:02d}s"
    return f"{minutes:02d}m{secs:02d}s"

def progress_bar(frac, width):
    frac = min(1.0, max(0.0, frac))
    filled = int(round(frac * width))
    return "#" * filled + "-" * (width - filled)

def monitor_line(kcu, rb_num, chunk_idx, n_chunks, t0, totals, start_event_cnt, args):
    elapsed = max(time.time() - t0, 1.0e-9)
    frac = (chunk_idx + 1) / max(n_chunks, 1)
    remaining = elapsed * (1.0 - frac) / frac if frac > 0 else 0.0

    event_cnt = read_node(kcu, rb_num, "EVENT_CNT")
    rx_fifo = read_node(kcu, rb_num, "RX_FIFO_OCCUPANCY")
    trig_enable = read_node(kcu, rb_num, "TRIG_ENABLE")
    trig_locked = read_node(kcu, rb_num, "TRIG_LOCKED")
    elink_enable = read_node(kcu, rb_num, "TRIG_ELINK_ENABLE")

    event_rate = (event_cnt - start_event_cnt) / elapsed
    data_rate = totals["data"] / elapsed

    line = (
        f"[MONITOR] [{progress_bar(frac, args.progress_width)}] "
        f"{100.0 * frac:5.1f}% "
        f"chunk={chunk_idx + 1}/{n_chunks} "
        f"elapsed={format_seconds(elapsed)} "
        f"eta={format_seconds(remaining)} "
        f"EVENT_CNT={event_cnt} "
        f"event_rate={event_rate:.1f}/s "
        f"decoded_data={totals['data']} "
        f"data_rate={data_rate:.1f}/s "
        f"RX_FIFO={rx_fifo} "
        f"TRIG_ENABLE={trig_enable} "
        f"TRIG_LOCKED={trig_locked} "
        f"ELINK_ENABLE={elink_enable}"
    )
    print(line, flush=True)

    return {
        "chunk": chunk_idx,
        "elapsed": elapsed,
        "remaining": remaining,
        "event_cnt": event_cnt,
        "event_rate": event_rate,
        "decoded_data": totals["data"],
        "data_rate": data_rate,
        "rx_fifo": rx_fifo,
        "trig_enable": trig_enable,
        "trig_locked": trig_locked,
        "trig_elink_enable": elink_enable,
    }

## Configure pixel trigger/readout masks and DAC settings for the requested run mode, then verify the selected pixel register readbacks
def configure_laser_pixel(etroc, args):
    row = args.row
    col = args.col
    dac_map = args._applied_dac_map
    dac = pixel_dac_value(row, col, args, args._baseline_dac_map)
    banner(f"CONFIGURE LASER PIXEL ({row},{col}) [mode={args.pixel_mode}, dac_mode={args.dac_mode}]")

    if not args.keep_other_pixels:
        step("Disable trigger and data readout paths for all pixels")
        etroc.wr_reg("disTrigPath", 1, broadcast=True)
        etroc.wr_reg("disDataReadout", 1, broadcast=True)

        step("Set all pixel thresholds to maximum DAC=1023") ## disable all pixel
        etroc.wr_reg("DAC", 1023, broadcast=True) ## disable all pixel
    else:
        warn("Keeping other pixels as-is; only selected pixel will be reopened")

    if args.pixel_mode == "all" or args.broadcast_dac or args.scan_hitmap:
        if args.dac_mode == "baseline-offset":
            step(f"Apply per-pixel thresholds from baseline YAML + offset={args.dac_offset}")
            write_dac_map(etroc, dac_map)
        else:
            step(f"Restore threshold for all pixels: DAC={dac}")
            etroc.wr_reg("DAC", dac, broadcast=True)
    else:
        step(f"Restore threshold: DAC={dac} at pixel ({row},{col})")
        etroc.wr_reg("DAC", dac, row=row, col=col)

    if args.scan_hitmap:
        step(f"Scan hitmap setup: keep triggers disabled; readout_mode={args.scan_readout_mode}")
        etroc.wr_reg("disTrigPath", 1, broadcast=True)
        if args.scan_readout_mode == "all":
            etroc.wr_reg("disDataReadout", 0, broadcast=True)
        else:
            etroc.wr_reg("disDataReadout", 1, broadcast=True)
    elif args.pixel_mode == "selected":
        step("Enable trigger/readout path for selected pixel only")
        etroc.wr_reg("disTrigPath", 0, row=row, col=col)
        etroc.wr_reg("disDataReadout", 0, row=row, col=col)
    elif args.pixel_mode == "readout-all":
        if args.scan_hitmap:
            step("Scan hitmap mode: open all-pixel readout, keep all triggers disabled")
            etroc.wr_reg("disDataReadout", 0, broadcast=True)
            etroc.wr_reg("disTrigPath", 1, broadcast=True)
        else:
            step("Enable selected pixel trigger, but open data readout for all pixels")
            etroc.wr_reg("disDataReadout", 0, broadcast=True)
            etroc.wr_reg("disTrigPath", 0, row=row, col=col)
            etroc.wr_reg("disDataReadout", 0, row=row, col=col)
    elif args.pixel_mode == "all":
        if args.stage_all_pixel_trigger_after_lock:
            step("Stage all-pixel mode: open readout now, keep trigger paths disabled until elink is locked")
            etroc.wr_reg("disTrigPath", 1, broadcast=True)
        else:
            step("Enable trigger/readout paths for all pixels")
            etroc.wr_reg("disTrigPath", 0, broadcast=True)
        etroc.wr_reg("disDataReadout", 0, broadcast=True)
    else:
        raise ValueError(f"Unknown pixel mode: {args.pixel_mode}")

    if args.pixel_mode != "all" and not args.scan_hitmap:
        step("Reassert selected pixel trigger/readout after broadcast writes")
        etroc.wr_reg("disTrigPath", 0, row=row, col=col)
        etroc.wr_reg("disDataReadout", 0, row=row, col=col)

    step("Disable charge injection")
    if args.pixel_mode == "all" or args.scan_hitmap:
        etroc.wr_reg("QInjEn", 0, broadcast=True)
    else:
        etroc.wr_reg("QInjEn", 0, row=row, col=col)

    readbacks = {
        "DAC": etroc.rd_reg("DAC", row=row, col=col),
        "disTrigPath": etroc.rd_reg("disTrigPath", row=row, col=col),
        "disDataReadout": etroc.rd_reg("disDataReadout", row=row, col=col),
        "QInjEn": etroc.rd_reg("QInjEn", row=row, col=col),
    }
    for key, actual in readbacks.items():
        expected = dac if key == "DAC" else 0
        if args.scan_hitmap:
            if key == "disTrigPath":
                expected = 1
            elif key == "disDataReadout":
                expected = 0 if args.scan_readout_mode == "all" else 1
        elif key == "disTrigPath" and args.pixel_mode == "all" and args.stage_all_pixel_trigger_after_lock:
            expected = 1
        info(f"pixel=({row},{col}) register={key:<14} expected={expected} actual={actual}")
        if actual != expected:
            raise RuntimeError(f"Pixel config readback failed for {key}: expected {expected}, got {actual}")

    banner("PIXEL CONFIGURATION VERIFIED")

## For staged all-pixel mode, wait until the trigger elink is ready before opening all pixel trigger paths, then verify the register readback.
def enable_staged_all_pixel_trigger(etroc, kcu, rb_num, args, trigger_info):
    if args.pixel_mode != "all" or not args.stage_all_pixel_trigger_after_lock:
        return

    banner("ENABLE STAGED ALL-PIXEL TRIGGER")
    step("Verify trigger elink before opening all pixel trigger paths")
    wait_for_trigger_ready(
        kcu=kcu,
        rb_num=rb_num,
        link=trigger_info["link"],
        elink_enable=trigger_info["trig_elink_enable"],
        timeout=args.trigger_ready_timeout,
        poll_interval=args.trigger_ready_poll,
        required=args.require_trigger_ready,
    )

    if args.burst_mode:
        step("Burst mode enabled: keep all-pixel trigger closed until each burst")
        etroc.wr_reg("disTrigPath", 1, broadcast=True)
        readback = etroc.rd_reg("disTrigPath", row=args.row, col=args.col)
        info(f"pixel=({args.row},{args.col}) register=disTrigPath expected=1 actual={readback}")
        if readback != 1:
            raise RuntimeError(f"All-pixel trigger close readback failed: expected 1, got {readback}")
        banner("STAGED ALL-PIXEL TRIGGER READY FOR BURST MODE")
        return

    step("Enable trigger paths for all pixels")
    etroc.wr_reg("disTrigPath", 0, broadcast=True)
    readback = etroc.rd_reg("disTrigPath", row=args.row, col=args.col)
    info(f"pixel=({args.row},{args.col}) register=disTrigPath expected=0 actual={readback}")
    if readback != 0:
        raise RuntimeError(f"All-pixel trigger enable readback failed: expected 0, got {readback}")

    step("Verify trigger elink after opening all pixel trigger paths")
    wait_for_trigger_ready(
        kcu=kcu,
        rb_num=rb_num,
        link=trigger_info["link"],
        elink_enable=trigger_info["trig_elink_enable"],
        timeout=args.trigger_ready_timeout,
        poll_interval=args.trigger_ready_poll,
        required=args.require_trigger_ready,
    )

    banner("STAGED ALL-PIXEL TRIGGER ENABLED")

## L1A delay setting
def set_l1a_delay(etroc, delay, row, col):
    if delay is None:
        warn("Skipping L1A delay write/readback")
        return

    step(f"Set L1A delay = {delay}")
    etroc.set_L1Adelay(delay=delay, broadcast=True)
    try:
        info(f"L1A readback at ({row},{col}) = {etroc.get_L1Adelay(row=row, col=col)}")
    except TypeError:
        info(f"L1A readback = {etroc.get_L1Adelay()}")

## Configure the ETROC/RB self-trigger path: select the trigger elink, enable the corresponding trigger masks, reset the trigger logic, and verify
## that the chosen link is locked and enabled before acquisition
def self_trigger_setup(etroc, module, kcu, rb_num, args):
    isolate = args.isolate_elink
    verbose = args.verbose
    banner(f"SELF-TRIGGER SETUP [RB{rb_num}, isolate={isolate}]")

    step("Disable TRIG_ENABLE before reconfiguring elinks")
    write_node(kcu, rb_num, "TRIG_ENABLE", 0)
    info(f"TRIG_ENABLE = {read_node(kcu, rb_num, 'TRIG_ENABLE')}")

    if verbose:
        module.show_status()

    step("Snapshot locked elinks before ETROC trigger register changes")
    former = module.get_locked_links()
    former_trig_locked = read_node(kcu, rb_num, "TRIG_LOCKED")

    step("Set trigger ETROC: singlePort=0, mergeTriggerData=0, triggerGranularity=4")
    etroc.wr_reg("singlePort", 0)
    etroc.wr_reg("mergeTriggerData", 0)
    etroc.wr_reg("triggerGranularity", 4)

    if isolate:
        step("Isolate mode: silence all other ETROCs on this module")
        for other in module.ETROCs:
            if other == etroc:
                continue
            other.wr_reg("singlePort", 0)
            other.wr_reg("mergeTriggerData", 1)
            other.wr_reg("triggerGranularity", 0)

    if args.trigger_link is not None and args.trigger_uplink_sel is not None:
        trig_uplink_sel = args.trigger_uplink_sel
        link = args.trigger_link
        step(
            "Use user-provided trigger elink: "
            f"uplink={trig_uplink_sel}, link={link}"
        )
    else:
        step("Snapshot locked elinks after ETROC trigger register changes")
        later = module.get_locked_links()
        lpgbt1_changes = [e for e in former["locked"][0] if e not in later["locked"][0]]
        lpgbt2_changes = [e for e in former["locked"][1] if e not in later["locked"][1]]

        if len(lpgbt1_changes) == 1 and len(lpgbt2_changes) == 0:
            trig_uplink_sel = 0
            link = lpgbt1_changes[0]
        elif len(lpgbt2_changes) == 1 and len(lpgbt1_changes) == 0:
            trig_uplink_sel = 1
            link = lpgbt2_changes[0]
        else:
            raise RuntimeError(
                "Could not uniquely identify trigger elink: "
                f"lPGBT1 changes={lpgbt1_changes}, lPGBT2 changes={lpgbt2_changes}. "
                "For all-pixel mode, retry with known values such as "
                "--trigger-uplink-sel 1 --trigger-link 18."
            )

    info(f"Trigger elink identified: uplink={trig_uplink_sel}, link={link}")

    step(f"Set TRIG_UPLINK_SEL = {trig_uplink_sel}")
    write_node(kcu, rb_num, "TRIG_UPLINK_SEL", trig_uplink_sel)
    time.sleep(2)

    expected_locked = former_trig_locked | (1 << link)
    curr_trig_locked = read_node(kcu, rb_num, "TRIG_LOCKED")
    for attempt in range(1, 6):
        if curr_trig_locked & (1 << link):
            break
        warn(
            f"Not locked yet ({attempt}/5): "
            f"current={bin(curr_trig_locked)}, required_bit={bin(1 << link)}, "
            f"original_expected={bin(expected_locked)}"
        )
        time.sleep(2)
        curr_trig_locked = read_node(kcu, rb_num, "TRIG_LOCKED")
    else:
        raise RuntimeError(
            f"Unable to lock trigger elink: current={bin(curr_trig_locked)}, required_bit={bin(1 << link)}"
        )

    info(f"TRIG_LOCKED = {curr_trig_locked} ({bin(curr_trig_locked)})")

    step("Set TRIG_ENABLE_MASK_0..6 = 0xffffffff")
    for i in range(7):
        write_node(kcu, rb_num, f"TRIG_ENABLE_MASK_{i}", 0xFFFFFFFF)

    step("Clear trigger logic")
    write_node(kcu, rb_num, "TRIG_CLEAR", 0x0FFFFFFF)

    if isolate:
        elink_enable = 1 << link
    else:
        elink_enable = curr_trig_locked
    step(f"Set TRIG_ELINK_ENABLE = {elink_enable} ({bin(elink_enable)})")
    write_node(kcu, rb_num, "TRIG_ELINK_ENABLE", elink_enable)

    step("Pulse SELF_TRIG_RESET")
    pulse_node(kcu, rb_num, "SELF_TRIG_RESET", delay=2)
    time.sleep(2)

    step(f"Reassert TRIG_UPLINK_SEL = {trig_uplink_sel}")
    write_node(kcu, rb_num, "TRIG_UPLINK_SEL", trig_uplink_sel)

    if args.reassert_elink_after_reset:
        step(f"Reassert TRIG_ELINK_ENABLE = {elink_enable} ({bin(elink_enable)})")
        write_node(kcu, rb_num, "TRIG_ELINK_ENABLE", elink_enable)

    step("Verify trigger elink after SELF_TRIG_RESET")
    final_status = wait_for_trigger_ready(
        kcu=kcu,
        rb_num=rb_num,
        link=link,
        elink_enable=elink_enable,
        timeout=args.trigger_ready_timeout,
        poll_interval=args.trigger_ready_poll,
        required=args.require_trigger_ready,
    )

    banner("SELF-TRIGGER SETUP COMPLETE")
    return {
        "trig_uplink_sel": trig_uplink_sel,
        "link": link,
        "trig_locked": final_status["trig_locked"],
        "trig_elink_enable": elink_enable,
        "post_reset_status": final_status,
    }

## FIFO drain
def drain_fifo_once(fifo, args):
    raw32 = read_fifo_words(fifo, args)
    info(f"Pre-run FIFO drain raw32 words = {len(raw32)}")
    return len(raw32)

## Run the self-trigger acquisition loop: reset counters, drain stale FIFO data,
## start triggers, read/decode FIFO chunks, accumulate summaries and hitmaps,
## then stop triggers and perform a final FIFO drain
def acquire(rb, kcu, rb_num, etroc, fifo, df, args, output_dir, trigger_info):
    from pilas_controller import check_emission
    check_emission(args.pilas_port)  # also requires the port to be visible
    banner("ACQUISITION")

    reset_event_counter(kcu, rb_num)
    drained_words = drain_fifo_once(fifo, args)

    start_status = daq_status(kcu, rb_num)
    print_daq_status("Start status", start_status)

    step("Guard trigger readiness before acquisition")
    wait_for_trigger_ready(
        kcu=kcu,
        rb_num=rb_num,
        link=trigger_info["link"],
        elink_enable=trigger_info["trig_elink_enable"],
        timeout=args.trigger_ready_timeout,
        poll_interval=args.trigger_ready_poll,
        required=args.require_trigger_ready,
    )

    chunks = []
    bad_chunks = []
    monitor_snapshots = []
    totals = Counter()
    total_hitmap = empty_hitmap()
    event_writers = open_event_outputs(output_dir, args)

    n_chunks = args.n_bursts if args.burst_mode else int(args.duration / args.read_interval)
    if n_chunks <= 0:
        raise ValueError("No acquisition chunks requested")

    step("Start self-trigger")
    rb.self_trig_start()
    t0 = time.time()
    last_monitor = 0.0
    start_event_cnt = start_status["event_cnt"]
    if args.burst_mode:
        info(
            f"Burst acquisition enabled: n_bursts={args.n_bursts}, "
            f"burst_width={args.burst_width}s, "
            f"post_burst_wait={args.post_burst_wait}s, "
            f"monitor_every={args.monitor_every}s"
        )
    else:
        info(
            f"Monitoring enabled: duration={args.duration}s, "
            f"read_interval={args.read_interval}s, chunks={n_chunks}, "
            f"monitor_every={args.monitor_every}s"
        )

    try:
        for chunk_idx in range(n_chunks):
            if args.burst_mode:
                do_all_pixel_burst(etroc, kcu, rb_num, args, chunk_idx)
            else:
                target = t0 + (chunk_idx + 1) * args.read_interval
                sleep_time = max(0, target - time.time())
                time.sleep(sleep_time)

            try:
                summary, payload = read_fifo_chunk(fifo, df, args, chunk_idx)
            except Exception as exc:
                warn(f"FIFO read failed at chunk {chunk_idx}: {exc}")
                try:
                    rb.self_trig_stop()
                    close_all_pixel_trigger(etroc, args, "FIFO read failure")
                    print_daq_status("Status after FIFO read failure", daq_status(kcu, rb_num))
                except Exception as shutdown_exc:
                    warn(f"Shutdown after FIFO read failure also failed: {shutdown_exc}")
                break

            save_chunk_payload(output_dir, payload)
            write_event_outputs(event_writers, payload)
            print_chunk(summary, force=summary["bad_chunk"], print_every=args.print_every)

            chunks.append(summary)
            if summary["bad_chunk"]:
                bad_chunks.append(summary["chunk"])

            add_chunk_totals(totals, summary)
            add_hitmap(total_hitmap, summary["hitmap_16x16"])

            no_decode_stop = (
                args.stop_if_no_decode_after_chunks > 0
                and chunk_idx + 1 >= args.stop_if_no_decode_after_chunks
                and totals["raw32_words"] > 0
                and totals["data"] == 0
            )
            if no_decode_stop:
                warn(
                    "Stopping early because FIFO words were observed but no ETROC "
                    f"data decoded after {chunk_idx + 1} chunks"
                )
                break

            if args.max_events is not None:
                current_events = event_target_value(kcu, rb_num, totals, start_event_cnt, args)
                if current_events >= args.max_events:
                    info(
                        f"Reached max events: {current_events} >= {args.max_events} "
                        f"using source={args.event_target_source}"
                    )
                    break

            now = time.time()
            should_monitor = (
                args.monitor_every > 0
                and (now - last_monitor >= args.monitor_every or chunk_idx == n_chunks - 1)
            )
            if should_monitor:
                snapshot = monitor_line(
                    kcu=kcu,
                    rb_num=rb_num,
                    chunk_idx=chunk_idx,
                    n_chunks=n_chunks,
                    t0=t0,
                    totals=totals,
                    start_event_cnt=start_event_cnt,
                    args=args,
                )
                monitor_snapshots.append(snapshot)
                last_monitor = now
    finally:
        step("Stop self-trigger")
        rb.self_trig_stop()
        close_all_pixel_trigger(etroc, args, "acquisition stop")

    step("Final FIFO drain after trigger stop")
    final_drain_ok = True
    final_drain_error = None
    try:
        final_summary, final_payload = read_fifo_chunk(fifo, df, args, n_chunks)
        save_chunk_payload(output_dir, final_payload)
        write_event_outputs(event_writers, final_payload)
        print_chunk(final_summary, force=True, print_every=1)
        chunks.append(final_summary)
        if final_summary["bad_chunk"]:
            bad_chunks.append(final_summary["chunk"])
        add_chunk_totals(totals, final_summary)
        add_hitmap(total_hitmap, final_summary["hitmap_16x16"])
    except Exception as exc:
        final_drain_ok = False
        final_drain_error = repr(exc)
        warn(f"Final FIFO drain failed after trigger stop: {exc}")

    final_status = daq_status(kcu, rb_num)
    close_event_outputs(event_writers)

    result = {
        "duration": args.duration,
        "read_interval": args.read_interval,
        "burst_mode": args.burst_mode,
        "n_bursts": args.n_bursts,
        "burst_width": args.burst_width,
        "post_burst_wait": args.post_burst_wait,
        "n_chunks_requested": n_chunks,
        "pre_run_drained_raw32_words": drained_words,
        "final_drain_ok": final_drain_ok,
        "final_drain_error": final_drain_error,
        "start_status": start_status,
        "final_status": final_status,
        "totals": dict(totals),
        "hitmap_16x16": total_hitmap,
        "top_pixels": top_hitmap_pixels(total_hitmap, n=20),
        "bad_chunks": bad_chunks,
        "monitor_snapshots": monitor_snapshots,
        "chunks": chunks,
        "output_files": output_files_summary(output_dir, args, event_writers),
    }

    return result

## Scan the requested pixel grid by enabling one trigger pixel at a time,
## reading the FIFO after each per-pixel trigger window, and accumulating
## per-trigger-pixel summaries plus the full run hitmap
def acquire_scan_hitmap(rb, kcu, rb_num, etroc, fifo, df, args, output_dir, trigger_info):
    from pilas_controller import check_emission
    check_emission(args.pilas_port)  # also requires the port to be visible
    banner("SCAN HITMAP ACQUISITION")

    rows = parse_index_range(args.scan_rows, "scan rows")
    cols = parse_index_range(args.scan_cols, "scan cols")
    scan_pixels = [(row, col) for row in rows for col in cols]
    n_chunks = len(scan_pixels)

    close_all_pixel_trigger(etroc, args, "scan setup")
    drained_words = drain_fifo_once(fifo, args)

    step("Guard trigger readiness before scan")
    wait_for_trigger_ready(
        kcu=kcu,
        rb_num=rb_num,
        link=trigger_info["link"],
        elink_enable=trigger_info["trig_elink_enable"],
        timeout=args.trigger_ready_timeout,
        poll_interval=args.trigger_ready_poll,
        required=args.require_trigger_ready,
    )

    chunks = []
    bad_chunks = []
    monitor_snapshots = []
    totals = Counter()
    total_hitmap = empty_hitmap()
    event_writers = open_event_outputs(output_dir, args)
    per_trigger_pixel = []

    original_row = args.row
    original_col = args.col

    t0 = time.time()
    last_monitor = 0.0
    scan_event_total = 0
    info(
        f"Scan enabled: rows={rows}, cols={cols}, pixels={n_chunks}, "
        f"per_pixel_duration={args.per_pixel_duration}s, "
        f"post_burst_wait={args.post_burst_wait}s, "
        f"scan_readout_mode={args.scan_readout_mode}, "
        "self_trigger_window=per-pixel"
    )

    try:
        for chunk_idx, (row, col) in enumerate(scan_pixels):
            check_emission(args.pilas_port)
            args.row = row
            args.col = col

            step(f"SCAN {chunk_idx:04d}: trigger pixel ({row},{col})")
            rb.self_trig_stop()
            etroc.wr_reg("disTrigPath", 1, broadcast=True)
            if args.scan_readout_mode == "selected":
                etroc.wr_reg("disDataReadout", 1, broadcast=True)
            drain_fifo_once(fifo, args)
            reset_event_counter(kcu, rb_num)

            before_status = daq_status(kcu, rb_num)

            if args.scan_readout_mode == "selected":
                etroc.wr_reg("disDataReadout", 0, row=row, col=col)
            etroc.wr_reg("disTrigPath", 0, row=row, col=col)

            rb.self_trig_start()
            time.sleep(args.per_pixel_duration)
            rb.self_trig_stop()

            etroc.wr_reg("disTrigPath", 1, row=row, col=col)
            if args.scan_readout_mode == "selected":
                etroc.wr_reg("disDataReadout", 1, row=row, col=col)
            if args.post_burst_wait > 0:
                time.sleep(args.post_burst_wait)

            after_status = daq_status(kcu, rb_num)
            event_delta = after_status["event_cnt"] - before_status["event_cnt"]
            scan_event_total += max(event_delta, 0)
            print_daq_status(f"SCAN {chunk_idx:04d} before FIFO read", after_status)

            try:
                summary, payload = read_fifo_chunk(fifo, df, args, chunk_idx)
            except Exception as exc:
                warn(f"FIFO read failed at scan pixel ({row},{col}) chunk {chunk_idx}: {exc}")
                try:
                    rb.self_trig_stop()
                    etroc.wr_reg("disTrigPath", 1, broadcast=True)
                    if args.scan_readout_mode == "selected":
                        etroc.wr_reg("disDataReadout", 1, broadcast=True)
                    print_daq_status("Status after scan FIFO failure", daq_status(kcu, rb_num))
                except Exception as shutdown_exc:
                    warn(f"Shutdown after scan FIFO failure also failed: {shutdown_exc}")
                break

            summary["trigger_row"] = row
            summary["trigger_col"] = col
            summary["event_delta"] = event_delta
            summary["pre_read_status"] = after_status
            payload["summary"] = summary

            save_chunk_payload(output_dir, payload)
            write_event_outputs(event_writers, payload)
            print_chunk(summary, force=True, print_every=1)

            chunks.append(summary)
            per_trigger_pixel.append(
                {
                    "trigger_row": row,
                    "trigger_col": col,
                    "event_delta": event_delta,
                    "raw32_words": summary["raw32_words"],
                    "data": summary["data"],
                    "selected_pixel_hits": summary["selected_pixel_hits"],
                    "top_pixels": summary["top_pixels"],
                    "toa": summary["toa"],
                    "tot": summary["tot"],
                    "cal": summary["cal"],
                }
            )
            if summary["bad_chunk"]:
                bad_chunks.append(summary["chunk"])

            add_chunk_totals(totals, summary)
            add_hitmap(total_hitmap, summary["hitmap_16x16"])

            now = time.time()
            should_monitor = (
                args.monitor_every > 0
                and (now - last_monitor >= args.monitor_every or chunk_idx == n_chunks - 1)
            )
            if should_monitor:
                snapshot = monitor_line(
                    kcu=kcu,
                    rb_num=rb_num,
                    chunk_idx=chunk_idx,
                    n_chunks=n_chunks,
                    t0=t0,
                    totals=totals,
                    start_event_cnt=0,
                    args=args,
                )
                monitor_snapshots.append(snapshot)
                last_monitor = now
    finally:
        args.row = original_row
        args.col = original_col
        step("Stop self-trigger")
        rb.self_trig_stop()
        close_all_pixel_trigger(etroc, args, "scan stop")
        if args.scan_hitmap and args.scan_readout_mode == "selected":
            etroc.wr_reg("disDataReadout", 1, broadcast=True)

    step("Final FIFO drain after scan")
    final_drain_ok = True
    final_drain_error = None
    try:
        final_summary, final_payload = read_fifo_chunk(fifo, df, args, n_chunks)
        final_summary["trigger_row"] = None
        final_summary["trigger_col"] = None
        final_payload["summary"] = final_summary
        save_chunk_payload(output_dir, final_payload)
        write_event_outputs(event_writers, final_payload)
        print_chunk(final_summary, force=True, print_every=1)
        chunks.append(final_summary)
        if final_summary["bad_chunk"]:
            bad_chunks.append(final_summary["chunk"])
        add_chunk_totals(totals, final_summary)
        add_hitmap(total_hitmap, final_summary["hitmap_16x16"])
    except Exception as exc:
        final_drain_ok = False
        final_drain_error = repr(exc)
        warn(f"Final FIFO drain failed after scan: {exc}")

    final_status = daq_status(kcu, rb_num)
    close_event_outputs(event_writers)

    return {
        "duration": args.per_pixel_duration * n_chunks,
        "read_interval": None,
        "scan_hitmap": True,
        "scan_rows": rows,
        "scan_cols": cols,
        "per_pixel_duration": args.per_pixel_duration,
        "n_chunks_requested": n_chunks,
        "pre_run_drained_raw32_words": drained_words,
        "scan_event_total": scan_event_total,
        "final_drain_ok": final_drain_ok,
        "final_drain_error": final_drain_error,
        "start_status": chunks[0]["pre_read_status"] if chunks else daq_status(kcu, rb_num),
        "final_status": final_status,
        "totals": dict(totals),
        "hitmap_16x16": total_hitmap,
        "top_pixels": top_hitmap_pixels(total_hitmap, n=20),
        "per_trigger_pixel": per_trigger_pixel,
        "bad_chunks": bad_chunks,
        "monitor_snapshots": monitor_snapshots,
        "chunks": chunks,
        "output_files": output_files_summary(output_dir, args, event_writers),
    }

# Connect to the KCU, initialize the requested readout board, attach the target module slot/module ID, and return the hardware handles used later
def connect_hardware(args):
    from tamalero.utils import get_kcu
    from tamalero.ReadoutBoard import ReadoutBoard

    banner("CONNECT HARDWARE")

    step(f"Connect KCU at {args.kcu}")
    kcu = get_kcu(args.kcu, control_hub=True, verbose=False)

    step(f"Initialize ReadoutBoard {args.rb} (config={args.configuration})")
    rb = ReadoutBoard(args.rb, kcu=kcu, config=args.configuration)

    step(f"Connect module slot={args.module}, moduleid={args.moduleid}")
    moduleids = [0] * rb.nmodules
    moduleids[args.module - 1] = args.moduleid
    rb.connect_modules(moduleids=moduleids, hard_reset=args.hard_reset, ext_vref=True)

    module_index = args.module - 1
    if rb.ver > 3:
        rb.select_module(module_index)

    module = rb.modules[module_index]
    module.show_status()
    return kcu, rb, module

def parse_args():
    parser = argparse.ArgumentParser(
        description="Standalone ETROC laser self-trigger DAQ with direct FIFO readout"
    )
    parser.add_argument("--kcu", default="192.168.0.10")
    parser.add_argument("--rb", default=0, type=int)
    parser.add_argument("--module", default=2, type=int, choices=range(1, 8))
    parser.add_argument("--moduleid", default=9999, type=int)
    parser.add_argument("--configuration", default="modulev2", choices=["modulev0b", "modulev1", "modulev2"])
    parser.add_argument("--etroc-pos", default=1, type=int, help="ETROC position on the module")
    parser.add_argument("--row", default=5, type=int)
    parser.add_argument("--col", default=5, type=int)
    parser.add_argument("--dac", default=434, type=int)
    parser.add_argument("--dac-mode", default="fixed", choices=["fixed", "baseline-offset"], help="fixed: use --dac; baseline-offset: use baseline YAML value + --dac-offset for each pixel")
    parser.add_argument("--baseline-yaml", default=None, help="Baseline scan YAML containing a 16x16 DAC map or row/col/DAC table")
    parser.add_argument("--dac-offset", default=20, type=int, help="Offset added to each baseline DAC value in --dac-mode baseline-offset")
    parser.add_argument("--dac-min", default=0, type=int)
    parser.add_argument("--dac-max", default=1023, type=int)
    parser.add_argument("--l1a-delay", default=36, type=int)
    parser.add_argument("--skip-l1a-delay", action="store_true")
    parser.add_argument("--duration", default=60.0, type=float)
    parser.add_argument("--read-interval", default=0.2, type=float)
    parser.add_argument("--burst-mode", action="store_true", help="For --pixel-mode all, keep all trigger paths closed except for short bursts, then read FIFO while triggers are closed",)
    parser.add_argument("--n-bursts", default=10, type=int, help="Number of all-pixel trigger bursts to take in --burst-mode",)
    parser.add_argument("--burst-width", default=0.001, type=float, help="Seconds to keep all-pixel trigger paths open for each burst",)
    parser.add_argument("--post-burst-wait", default=0.02, type=float, help="Seconds to wait after closing all-pixel trigger paths before FIFO read",)
    parser.add_argument("--scan-hitmap", action="store_true", help=("Build a hitmap by scanning one trigger pixel at a time while all-pixel readout is open"),)
    parser.add_argument("--scan-rows", default="0:16", help="Rows to scan, either start:stop, comma list, or one value",)
    parser.add_argument("--scan-cols", default="0:16", help="Columns to scan, either start:stop, comma list, or one value",)
    parser.add_argument("--per-pixel-duration", default=0.1, type=float, help="Seconds to open each trigger pixel during --scan-hitmap",)
    parser.add_argument("--scan-readout-mode", choices=["selected", "all"], default="selected", help=("Readout mode during --scan-hitmap. selected opens only the scanned pixel readout for each step; all keeps all pixel readout open."),)
    parser.add_argument("--isolate-elink", action="store_true")
    parser.add_argument("--trigger-uplink-sel", default=None, type=int, choices=[0, 1], help="Known trigger uplink to use instead of lock-change auto-detection",)
    parser.add_argument("--trigger-link", default=None, type=int, help="Known trigger elink to use instead of lock-change auto-detection",)
    parser.add_argument("--trigger-ready-timeout", default=10.0, type=float)
    parser.add_argument("--trigger-ready-poll", default=0.5, type=float)
    parser.add_argument("--require-trigger-ready", action="store_true", default=True, help="Abort before acquisition if the trigger elink is not locked and enabled",)
    parser.add_argument("--no-require-trigger-ready", action="store_false", dest="require_trigger_ready", help="Warn instead of aborting when trigger readiness checks fail",)
    parser.add_argument("--reassert-elink-after-reset", action="store_true", default=True, help="Rewrite TRIG_ELINK_ENABLE after SELF_TRIG_RESET",)
    parser.add_argument("--no-reassert-elink-after-reset", action="store_false", dest="reassert_elink_after_reset",)
    parser.add_argument("--keep-other-pixels", action="store_true")
    parser.add_argument("--pixel-mode", default="selected", choices=["selected", "readout-all", "all"], help=("selected: trigger/readout only selected pixel; readout-all: selected pixel trigger with all-pixel data readout; all: all pixels can trigger and all pixels are read out"),)
    parser.add_argument("--broadcast-dac", action="store_true", help="Write --dac to all 16x16 pixels instead of only the selected pixel",)
    parser.add_argument("--stage-all-pixel-trigger-after-lock", action="store_true", default=True, help=("For --pixel-mode all, keep pixel trigger paths disabled until after the trigger elink is locked, then open all trigger paths"),)
    parser.add_argument("--no-stage-all-pixel-trigger-after-lock", action="store_false", dest="stage_all_pixel_trigger_after_lock", help="Open all pixel trigger paths before trigger elink setup",)
    parser.add_argument("--max-events", default=None, type=int)
    parser.add_argument("--event-target-source", default="selected", choices=["event_cnt", "selected", "headers", "data"], help="Counter used by --max-events to stop acquisition early",)
    parser.add_argument("--hard-reset", action="store_true")
    parser.add_argument("--merge-order", default="high-low", choices=["high-low", "low-high"])
    parser.add_argument("--fifo-dispatch", action="store_true", default=True)
    parser.add_argument("--no-fifo-dispatch", action="store_false", dest="fifo_dispatch", help="Call FIFO.read(dispatch=False) for firmware/raw FIFO diagnostics",)
    parser.add_argument("--decode-mode", default="auto", choices=["auto", "legacy", "merge-high-low", "merge-low-high", "direct"], help="FIFO word interpretation for DataFrame.read(); legacy uses --merge-order",)
    parser.add_argument("--save-decode-probe", action="store_true", default=True)
    parser.add_argument("--probe-decoded-preview", default=8, type=int)
    parser.add_argument("--no-save-decode-probe", action="store_false", dest="save_decode_probe", help="Do not save a small diagnostic pickle when auto decode finds no ETROC frames",)
    parser.add_argument("--stop-if-no-decode-after-chunks", default=10, type=int, help="Stop early after this many chunks if FIFO has words but no decoded data; set 0 to disable",)
    parser.add_argument("--save-raw", action="store_true")
    parser.add_argument("--save-decoded", action="store_true")
    parser.add_argument("--save-root", action="store_true", default=True, help="Save full event-level decoded information to events.root")
    parser.add_argument("--no-save-root", action="store_false", dest="save_root")
    parser.add_argument("--root-include-raw", action="store_true", help="Include 64-bit decoded raw words in the ROOT Events tree")
    parser.add_argument("--save-raw-dat", action="store_true", help="Save raw FIFO 32-bit words to raw32.dat as uint32 little-endian binary")
    parser.add_argument("--save-events-json-gz", action="store_true", help="Optional JSON-lines gzip dump of event-level records")
    parser.add_argument("--print-every", default=1, type=int)
    parser.add_argument("--monitor-every", default=1.0, type=float)
    parser.add_argument("--progress-width", default=24, type=int)
    parser.add_argument("--output-dir", default="dy_laser_self_trigger_run")
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--move_y", "--move", type=safe_position_mm, help="Absolute Y target in mm (0 <= position < 100)")
    parser.add_argument("--motion-port", default="auto", help="Serial port for the motion stage (default: detect the single USB APT controller)")
    parser.add_argument("--motion-channel", type=int, choices=(1, 2), default=1)
    parser.add_argument("--motion-timeout", type=positive_timeout, default=60.0,
                        help="Seconds to wait for stage movement; helper gets 30 additional seconds for connection/cleanup")
    parser.add_argument("--pilas-port", default=os.environ.get("PILAS_PORT", "auto"), help="PILAS port; default PILAS_PORT or known-adapter discovery")
    parser.add_argument("--tune", type=float, help="Tune laser power to target value (non-negative)")
    return parser.parse_args()

def move_stage(args):
    try:
        subprocess.run(
            [sys.executable, "-u", str(Path(__file__).resolve().with_name("dy_motion_v1.py")),
             "--move", str(args.move_y), "--port", args.motion_port,
             "--channel", str(args.motion_channel), "--timeout", str(args.motion_timeout)],
            check=True,
            timeout=args.motion_timeout + 30.0,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            f"Motion helper timed out on {args.motion_port}, channel {args.motion_channel}. "
            "Acquisition aborted. The helper was terminated; stage stop is not confirmed. "
            "Check the controller and the last motion log before retrying."
        ) from exc


def main():
    try:
        sys.stdout.reconfigure(line_buffering=True)
        sys.stderr.reconfigure(line_buffering=True)
    except AttributeError:
        pass

    args = parse_args()
    from pilas_controller import check_emission, require_laser_port
    try:
        args.pilas_port = require_laser_port(args.pilas_port)
        check_emission(args.pilas_port)
    except RuntimeError as exc:
        raise SystemExit(f"Error: {exc}") from None
    if (args.trigger_link is None) != (args.trigger_uplink_sel is None):
        raise ValueError(
            "--trigger-link and --trigger-uplink-sel must be provided together"
        )
    if args.dac_mode == "baseline-offset" and args.baseline_yaml is None:
        raise ValueError("--dac-mode baseline-offset requires --baseline-yaml")
    if args.burst_mode and args.pixel_mode != "all":
        raise ValueError("--burst-mode is only supported with --pixel-mode all")
    if args.burst_mode and not args.stage_all_pixel_trigger_after_lock:
        raise ValueError("--burst-mode requires --stage-all-pixel-trigger-after-lock")
    if args.scan_hitmap:
        if args.burst_mode:
            raise ValueError("--scan-hitmap and --burst-mode are separate modes")
        args.pixel_mode = "readout-all"
        parse_index_range(args.scan_rows, "scan rows")
        parse_index_range(args.scan_cols, "scan cols")

    from tamalero.FIFO import FIFO
    from tamalero.DataFrame import DataFrame

    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    args._output_dir = output_dir
    args._decode_probe_saved = False
    args._event_index = 0
    args._baseline_dac_map = load_baseline_dac_map(args.baseline_yaml)
    args._applied_dac_map = build_applied_dac_map(args, args._baseline_dac_map)
    args._dac_config = dac_config_summary(args)

    kcu, rb, module = connect_hardware(args)

    etroc = module.ETROCs[args.etroc_pos]
    connected = etroc.is_connected()
    info(f"ETROC[{args.etroc_pos}].is_connected() = {connected}")
    if not connected:
        raise RuntimeError(f"ETROC[{args.etroc_pos}] is not connected")

    configure_laser_pixel(etroc=etroc, args=args)
    set_l1a_delay(
        etroc=etroc,
        delay=None if args.skip_l1a_delay else args.l1a_delay,
        row=args.row,
        col=args.col,
    )
    trigger_info = self_trigger_setup(
        etroc=etroc,
        module=module,
        kcu=kcu,
        rb_num=args.rb,
        args=args,
    )
    enable_staged_all_pixel_trigger(
        etroc=etroc,
        kcu=kcu,
        rb_num=args.rb,
        args=args,
        trigger_info=trigger_info,
    )

    if args.move_y is not None:
        print(f"Moving the motion stage to absolute Y position: {args.move_y} mm")
        move_stage(args)
            
    if args.tune is not None:
        if args.tune < 0.0:
            print(f"Invalid tune value: {args.tune}. Must be non-negative.")
            exit()
        else:
            print(f"Tuning the laser power to: {args.tune}")
            subprocess.run(
                [sys.executable, str(Path(__file__).resolve().with_name("pilas_controller.py")),
                 "--port", args.pilas_port, "--tune", str(args.tune)],
                check=True,
            )

    fifo = FIFO(rb)
    df = DataFrame()

    if args.scan_hitmap:
        result = acquire_scan_hitmap(
            rb=rb,
            kcu=kcu,
            rb_num=args.rb,
            etroc=etroc,
            fifo=fifo,
            df=df,
            args=args,
            output_dir=output_dir,
            trigger_info=trigger_info,
        )
    else:
        result = acquire(
            rb=rb,
            kcu=kcu,
            rb_num=args.rb,
            etroc=etroc,
            fifo=fifo,
            df=df,
            args=args,
            output_dir=output_dir,
            trigger_info=trigger_info,
        )

    summary = {
        "version": "v9",
        "args": vars(args),
        "dac_config": args._dac_config,
        "trigger_info": trigger_info,
        "result": result,
    }
    summary_path = output_dir / "summary.json"
    with open(summary_path, "w") as handle:
        json.dump(summary, handle, indent=2, default=str)

    banner("SUMMARY")
    print(json.dumps(summary["result"]["totals"], indent=2), flush=True)
    info(f"Top pixels = {result['top_pixels']}")
    info(f"Final EVENT_CNT = {result['final_status']['event_cnt']}")
    info(f"Final RX_FIFO_OCCUPANCY = {result['final_status']['rx_fifo']}")
    info(f"Bad chunks = {result['bad_chunks']}")
    info(f"Wrote {summary_path}")

    if result["final_status"]["rx_fifo"] == 0 and result["totals"]["data"] > 0:
        info("SUCCESS: decoded data observed and FIFO is empty after final drain")
    else:
        warn("Check summary: either no decoded data or FIFO did not fully drain")

if __name__ == "__main__":
    main()
