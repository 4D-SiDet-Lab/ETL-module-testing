#!/usr/bin/env python3
"""Offline ROOT writer comparison using every event from an existing ROOT file.

Does not import hardware adapters or issue device commands. Replays v12's recorded
chunk grouping, then writes the same records with the new batched writer. Verifies
all event fields/types/order against both the input and the reference rewrite.
"""

import argparse
from itertools import groupby
import json
from pathlib import Path
import time

import dy_laser_self_trigger_standalone_v12 as reference
from laser_daq.output import write_json
from laser_daq.root_writer import RootEventWriter


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input")
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--batch-records", type=int, default=1000)
    args = parser.parse_args()
    if args.batch_records <= 0:
        parser.error("batch-records must be positive")
    import awkward as ak
    import uproot

    directory = Path(args.output_dir).resolve()
    directory.mkdir(parents=True, exist_ok=False)
    source = Path(args.input).resolve()
    handler = uproot.source.file.MemmapSource
    with uproot.open(source, handler=handler) as root:
        include_raw = "raw" in root["Events"].keys()
        names = list(reference.root_branch_types(include_raw))
        records = ak.to_list(root["Events"].arrays(names))
        source_types = root["Events"].typenames()
    print(f"Loaded {len(records)} records; beginning writer comparison", flush=True)
    results = {"input": str(source), "records": len(records), "batch_records": args.batch_records}
    for name, writer_type in (("reference", reference.RootEventWriter), ("batched", RootEventWriter)):
        path = directory / f"{name}.root"
        batches = ([list(group) for _, group in groupby(records, key=lambda record: record["chunk"])]
                   if name == "reference" else
                   [records[start:start+args.batch_records] for start in range(0, len(records), args.batch_records)])
        start = time.perf_counter()
        writer = writer_type(path, include_raw=include_raw)
        try:
            for batch in batches:
                writer.extend(batch)
        finally:
            writer.close()
        seconds = time.perf_counter() - start
        with uproot.open(path, handler=handler) as root:
            assert root["Events"].typenames() == source_types, f"{name}: schema changed"
            assert ak.to_list(root["Events"].arrays(names)) == records, f"{name}: event values/order changed"
        results[name] = {"seconds": seconds, "extensions": len(batches), "bytes": path.stat().st_size,
                         "exact_fields_types_order": True}
        print(f"{name}: {seconds:.3f}s, {len(batches)} extensions, exact values verified", flush=True)
    results["writer_speed_ratio"] = results["reference"]["seconds"] / results["batched"]["seconds"]
    write_json(directory / "benchmark.json", results)
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
