"""v12's ROOT schema with explicitly typed, batched jagged arrays."""

from itertools import chain

import dy_laser_self_trigger_standalone_v12 as reference


def records_to_arrays(records, include_raw=False):
    import awkward as ak
    import numpy as np

    arrays = {}
    for name, dtype in reference.root_branch_types(include_raw).items():
        if isinstance(dtype, str):
            values = [record.get(name, []) for record in records]
            counts = np.asarray([len(value) for value in values], dtype=np.int64)
            flat = np.asarray(list(chain.from_iterable(values)), dtype=dtype.removeprefix("var * "))
            arrays[name] = ak.unflatten(flat, counts)
        else:
            default = -1 if name in ("event", "chunk", "l1counter", "nhits_trail") else 0
            arrays[name] = np.asarray([int(record.get(name, default)) for record in records], dtype=dtype)
    return arrays


class RootEventWriter(reference.RootEventWriter):
    def __init__(self, path, include_raw=False, enabled=True):
        super().__init__(path, include_raw=include_raw, enabled=enabled)
        if enabled:
            records_to_arrays([], include_raw)  # load array dependencies before triggering
            self.file.mktree("Events", self.branch_types)
            self.tree = self.file["Events"]
            self.tree_created = True

    def extend(self, records):
        if not self.enabled or not records:
            return
        arrays = records_to_arrays(records, self.include_raw)
        self.tree.extend(arrays)
        self.n_records += len(records)
