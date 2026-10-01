"""One hardware owner, reused across points; no device is opened on import."""

from copy import copy
from dataclasses import replace
from pathlib import Path
import sys
import time

import dy_laser_self_trigger_standalone_v12 as reference
from motion_safety import safe_position_mm
from laser_homing import require_homed
import pilas_controller as pilas


POSITION_STEP_MM = 1 / 409600


class HardwareSession:
    def __init__(self, settings):
        self.settings = settings
        self.args = settings.reference_args()  # load/validate baseline before hardware access
        self.rb = self.stage = self.laser = None
        self.setup_seconds = None

    def __enter__(self):
        start = time.monotonic()
        try:
            from tamalero.FIFO import FIFO
            from tamalero.DataFrame import DataFrame

            self.kcu, self.rb, module = reference.connect_hardware(self.args)
            self.stop()
            self.etroc = module.ETROCs[self.settings.etroc_pos]
            if not self.etroc.is_connected():
                raise RuntimeError("Selected ETROC is not connected")
            reference.configure_laser_pixel(self.etroc, self.args)
            reference.set_l1a_delay(self.etroc, self.settings.l1a_delay,
                                    self.settings.row, self.settings.col)
            self.trigger_info = reference.self_trigger_setup(
                self.etroc, module, self.kcu, self.settings.rb, self.args)
            self.fifo = FIFO(self.rb)
            self.df_factory = DataFrame
            self.setup_seconds = time.monotonic() - start
            return self
        except BaseException:
            self.__exit__(*sys.exc_info())
            raise

    def _open_stage(self):
        if self.stage is None:
            from pylablib.devices import Thorlabs

            self.stage = Thorlabs.KinesisMotor(self.settings.stage_port,
                scale=(409600, 1, 1), is_rack_system=True)

    def current_position(self):
        self._open_stage()
        return self._position()

    def select_qc_pixels(self, rows):
        """QC allowlist only; reuse selected-pixel setup and keep all others off."""
        rows = tuple(rows)
        if not rows or any(row not in (3, 2, 1, 0) for row in rows) or self.settings.col != 15:
            raise ValueError("QC permits only r3c15, r2c15, r1c15, r0c15")
        self.stop()
        if reference.read_node(self.kcu, self.settings.rb, "TRIG_ENABLE") != 0:
            raise RuntimeError("Trigger stop readback failed; refusing pixel changes")
        self.settings = replace(self.settings, row=rows[0])
        self.args.row = rows[0]
        reference.configure_laser_pixel(self.etroc, self.args)
        for row in rows:
            dac = reference.pixel_dac_value(row, 15, self.args, self.args._baseline_dac_map)
            if not 0 <= dac < 1023:
                raise ValueError(f"QC active DAC invalid for r{row}c15")
            reference.set_l1a_delay(self.etroc, self.settings.l1a_delay, row, 15)
            for name, value in (("DAC", dac), ("QInjEn", 0), ("disTrigPath", 0), ("disDataReadout", 0)):
                self.etroc.wr_reg(name, value, row=row, col=15)
                if self.etroc.rd_reg(name, row=row, col=15) != value:
                    raise RuntimeError(f"QC register readback failed: r{row}c15 {name}")

    def disable_qc_pixels(self):
        self.stop()
        for name, value in (("disTrigPath", 1), ("disDataReadout", 1), ("DAC", 1023)):
            self.etroc.wr_reg(name, value, broadcast=True)

    def _position(self):
        channel = self.settings.stage_channel
        require_homed(self.stage, channel)
        position = safe_position_mm(self.stage.get_position(channel=channel))
        status = self.stage.get_status(channel=channel)
        if "homed" not in status or any(
                name.startswith(("moving", "jogging", "homing")) for name in status):
            raise RuntimeError("Stage must already be homed and stationary; no homing is performed")
        return position

    def _open_laser(self):
        if self.laser is not None:
            return
        import serial

        self.laser = serial.Serial(port=None, baudrate=19200, bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE, stopbits=serial.STOPBITS_ONE, timeout=2,
            write_timeout=2, xonxoff=False, rtscts=False, dsrdtr=False, exclusive=True)
        self.laser.dtr = self.laser.rts = False
        self.laser.port = self.settings.pilas_port
        self.laser.open()
        pilas.verify_protocol(pilas.read_identity(self.laser))

    def prepare(self, point, directory):
        # Validate again at the hardware boundary, even for programmatic callers.
        target = safe_position_mm(point.position_mm)
        tune = pilas.percent(str(point.tune))
        self.stop()
        if reference.read_node(self.kcu, self.settings.rb, "TRIG_ENABLE") != 0:
            raise RuntimeError("Trigger stop readback failed; refusing motion/TUNE changes")
        self._open_stage()
        current = self._position()
        if abs(current - target) > POSITION_STEP_MM:
            self.stage.move_to(target, channel=self.settings.stage_channel)
            self.stage.wait_move(channel=self.settings.stage_channel, timeout=30)
        actual = self._position()
        if abs(actual - target) > 0.001:
            raise RuntimeError(f"Stage position mismatch: requested {target}, read {actual}")
        self._open_laser()
        pilas.apply_tune(self.laser, tune)  # read back mode/settings every point
        args = copy(self.args)
        args._output_dir = Path(directory)
        args._event_index = 0
        args._decode_probe_saved = False
        self.run_args = args
        self.df = self.df_factory()
        self.ensure_ready()
        return {"requested_position_mm": target, "position_mm": actual, "tune": float(tune)}

    def ensure_ready(self):
        reference.wait_for_trigger_ready(self.kcu, self.settings.rb,
            self.trigger_info["link"], self.trigger_info["trig_elink_enable"],
            timeout=self.args.trigger_ready_timeout, poll_interval=self.args.trigger_ready_poll,
            required=True)

    def reset(self):
        self.stop()
        self.fifo.reset()
        reference.reset_event_counter(self.kcu, self.settings.rb)

    def start(self):
        self.rb.self_trig_start()

    def stop(self):
        if self.rb is not None:
            self.rb.self_trig_stop()

    def status(self):
        return reference.daq_status(self.kcu, self.settings.rb)

    def event_count(self):
        return reference.read_node(self.kcu, self.settings.rb, "EVENT_CNT")

    def lost_words(self):
        return self.fifo.get_lost_word_count()

    def read_chunk(self, index):
        # Preserve reference FIFO transaction sizes, decoder, and per-chunk grouping.
        return reference.read_fifo_chunk(self.fifo, self.df, self.run_args, index)

    def __exit__(self, exc_type, exc, traceback):
        errors = []
        try:
            self.stop()
        except Exception as error:
            errors.append(error)
        for resource in (self.stage, self.laser):
            if resource is not None:
                try:
                    resource.close()
                except Exception as error:
                    errors.append(error)
        self.stage = self.laser = None
        if errors:
            if exc is not None:
                exc.add_note("Session cleanup errors: " + repr(errors))
            else:
                raise ExceptionGroup("Session cleanup failed", errors)
        return False
