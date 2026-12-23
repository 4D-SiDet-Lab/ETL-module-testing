"""Validated run settings, independent of hardware and command-line parsing."""

from dataclasses import asdict, dataclass
import math
from pathlib import Path
import os
from types import SimpleNamespace

import dy_laser_self_trigger_standalone_v12 as reference
from motion_safety import safe_position_mm
from pilas_controller import percent
from labjack_controller import position_mm as safe_z_mm


@dataclass(frozen=True)
class Point:
    position_mm: float
    tune: float
    z_mm: float | None = None

    def __post_init__(self):
        safe_position_mm(self.position_mm)
        percent(str(self.tune))
        if self.z_mm is not None:
            safe_z_mm(self.z_mm)


@dataclass(frozen=True)
class Settings:
    baseline_yaml: str
    row: int = 4
    col: int = 15
    kcu: str = "192.168.0.10"
    rb: int = 0
    module: int = 1
    moduleid: int = 667
    etroc_pos: int = 1
    configuration: str = "modulev2"
    dac_offset: int = 20
    l1a_delay: int = 36
    stage_port: str = "/dev/ttyUSB0"
    stage_channel: int = 1
    pilas_port: str = os.environ.get("PILAS_PORT", "auto")
    labjack_port: str = "auto"
    max_events: int | None = 20000
    duration: float | None = None
    timeout: float = 180.0
    read_interval: float = 0.002
    idle_max_interval: float = 0.02
    counter_interval: float = 0.05
    monitor_interval: float = 10.0
    batch_records: int = 1000
    flush_interval: float = 1.0
    writer_queue_size: int = 8
    writer_queue_timeout: float = 10.0
    root_include_raw: bool = False
    save_raw_dat: bool = False
    save_decoded: bool = False
    decode_mode: str = "auto"

    def __post_init__(self):
        if not (0 <= self.row < 16 and 0 <= self.col < 16):
            raise ValueError("row and col must be in 0..15")
        if not 1 <= self.module <= 7 or not 0 <= self.etroc_pos < 4 or self.rb < 0:
            raise ValueError("Invalid module, ETROC, or readout board")
        if self.stage_channel not in (1, 2):
            raise ValueError("Stage channel must be 1 or 2")
        if self.configuration not in ("modulev0b", "modulev1", "modulev2"):
            raise ValueError("Unsupported board configuration")
        if self.decode_mode not in ("auto", "merge-low-high", "merge-high-low", "direct"):
            raise ValueError("Unsupported decode mode")
        if (self.max_events is None) == (self.duration is None):
            raise ValueError("Choose exactly one of max_events and duration")
        if self.max_events is not None and not 0 < self.max_events < 2**32:
            raise ValueError("max_events must be positive and below the counter rollover")
        for name in ("timeout", "read_interval", "idle_max_interval", "counter_interval",
                     "monitor_interval", "flush_interval", "writer_queue_timeout"):
            value = getattr(self, name)
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be finite and positive")
        if self.duration is not None and (not math.isfinite(self.duration) or self.duration <= 0):
            raise ValueError("duration must be finite and positive")
        if self.duration is not None and self.timeout < self.duration:
            raise ValueError("timeout must be at least duration")
        if self.idle_max_interval < self.read_interval:
            raise ValueError("idle_max_interval must be at least read_interval")
        if min(self.batch_records, self.writer_queue_size) < 1:
            raise ValueError("Writer batch and queue sizes must be positive")
        if not Path(self.baseline_yaml).is_file():
            raise ValueError(f"Baseline file does not exist: {self.baseline_yaml}")

    def reference_args(self):
        """Adapt the small supported configuration to v12's unchanged helpers."""
        args = SimpleNamespace(**asdict(self))
        args.dac_mode, args.dac, args.dac_min, args.dac_max = "baseline-offset", 434, 0, 1023
        args.pixel_mode = "selected"
        args.keep_other_pixels = args.broadcast_dac = args.scan_hitmap = False
        args.hard_reset = args.isolate_elink = args.verbose = False
        args.trigger_link = args.trigger_uplink_sel = None
        args.trigger_ready_timeout, args.trigger_ready_poll = 10.0, 0.5
        args.require_trigger_ready = args.reassert_elink_after_reset = True
        args.stage_all_pixel_trigger_after_lock = True
        args.merge_order = "high-low"
        args.fifo_dispatch = args.save_decode_probe = True
        args.probe_decoded_preview = 8
        args.save_raw = False
        args._baseline_dac_map = reference.load_baseline_dac_map(self.baseline_yaml)
        args._applied_dac_map = reference.build_applied_dac_map(args, args._baseline_dac_map)
        args._dac_config = reference.dac_config_summary(args)
        return args
