"""One hardware owner, reused across points; no device is opened on import."""

from copy import copy
from dataclasses import replace
from pathlib import Path
import sys
import time

import dy_laser_self_trigger_standalone_v12 as reference
from motion_safety import check_position_mm, check_xy_move
from laser_homing import AXIS_CHANNELS, require_homed, require_velocity
from labjack_controller import position_mm as safe_z_mm
import pilas_controller as pilas


POSITION_STEP_MM = 1 / 409600
STAGE_CHANNELS = tuple(sorted(AXIS_CHANNELS.values()))  # Y and X
SELECTABLE_COLUMNS = (13, 14, 15)  # column 15 is lit; 14 and 13 see light through it


class HardwareSession:
    def __init__(self, settings):
        self.settings = settings
        self.args = settings.reference_args()  # load/validate baseline before hardware access
        self.rb = self.stage = self.laser = self.labjack = None
        self.setup_seconds = None

    def __enter__(self):
        start = time.monotonic()
        try:
            # Fail before board configuration, stage motion, or trigger setup.
            self._open_laser()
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

            stage = Thorlabs.KinesisMotor(self.settings.stage_port,
                scale=(409600, 1, 1), is_rack_system=True)
            try:
                # Speed only resets on power loss, so check it once per connection.
                for channel in STAGE_CHANNELS:
                    require_velocity(stage, channel)
            except BaseException:
                stage.close()
                raise
            self.stage = stage

    def temperatures(self):
        """Readout-board temperatures (board ADC reads). ETROC registers are never written:
        its temperature-sensor read would power the sensor up if it were off."""
        result = {}
        for name, read in (("rb", lambda: self.rb.read_temp()),
                           ("daq_lpgbt_c", lambda: self.rb.DAQ_LPGBT.get_lpgbt_temp())):
            try:
                value = read()
                result.update({f"rb_{k}": float(v) for k, v in value.items()} if isinstance(value, dict)
                              else {name: float(value)})
            except Exception as exc:  # diagnostics only; never stop the scan
                result[f"{name}_error"] = repr(exc)
        return result

    def x_readback(self):
        """Read-only X (channel 2) position; this code never commands X motion."""
        self._open_stage()
        return float(self.stage.get_position(channel=AXIS_CHANNELS["x"]))

    def current_position(self):
        self._open_stage()
        return self._position()

    def _open_labjack(self):
        if self.labjack is None:
            from labjack_controller import LabJack
            self.labjack = LabJack(self.settings.labjack_port)

    def require_axes_homed(self):
        self._open_stage()
        self._position()
        self._open_labjack()
        self.labjack.require_homed()

    def select_qc_pixels(self, rows, col=15):
        """Columns 13-15 allowlist; reuse selected-pixel setup and keep all others off.

        Columns 14 and 13 are only read through the column-15 laser spot (MIP
        resolution scans): selecting them changes thresholds, never X.
        """
        rows = tuple(rows)
        if (not rows or any(row not in range(16) for row in rows) or col not in SELECTABLE_COLUMNS
                or self.settings.col not in SELECTABLE_COLUMNS):
            raise ValueError("Pixel selection permits only columns 13..15, rows 0..15")
        self.stop()
        if reference.read_node(self.kcu, self.settings.rb, "TRIG_ENABLE") != 0:
            raise RuntimeError("Trigger stop readback failed; refusing pixel changes")
        self.settings = replace(self.settings, row=rows[0], col=col)
        self.args.row, self.args.col = rows[0], col  # also the decoder's selected_pixel_hit
        reference.configure_laser_pixel(self.etroc, self.args)
        for row in rows:
            dac = reference.pixel_dac_value(row, col, self.args, self.args._baseline_dac_map)
            if not 0 <= dac < 1023:
                raise ValueError(f"QC active DAC invalid for r{row}c{col}")
            reference.set_l1a_delay(self.etroc, self.settings.l1a_delay, row, col)
            for name, value in (("DAC", dac), ("QInjEn", 0), ("disTrigPath", 0), ("disDataReadout", 0)):
                self.etroc.wr_reg(name, value, row=row, col=col)
                if self.etroc.rd_reg(name, row=row, col=col) != value:
                    raise RuntimeError(f"QC register readback failed: r{row}c{col} {name}")

    def disable_qc_pixels(self):
        self.stop()
        for name, value in (("disTrigPath", 1), ("disDataReadout", 1), ("DAC", 1023)):
            self.etroc.wr_reg(name, value, broadcast=True)

    def _position(self):
        # Lock: both X and Y channels must be homed and stationary before any
        # Y motion or trigger start, even though scans move only stage_channel.
        for channel in STAGE_CHANNELS:
            require_homed(self.stage, channel)
        position = check_position_mm(self.stage.get_position(channel=self.settings.stage_channel),
                                     self.settings.stage_channel)
        for channel in STAGE_CHANNELS:
            status = self.stage.get_status(channel=channel)
            if "homed" not in status or any(
                    name.startswith(("moving", "jogging", "homing")) for name in status):
                raise RuntimeError(f"Stage channel {channel} must already be homed and stationary; "
                                   "no homing is performed")
        return position

    def _open_laser(self):
        # Runs on session entry, every point, and every trigger start; the
        # emission button can be off while the controller still answers.
        if self.laser is not None:
            pilas.require_laser_port(self.laser.port)
            pilas.require_emission(self.laser)
            return
        import serial

        port = pilas.require_laser_port(self.settings.pilas_port)
        self.laser = serial.Serial(port=None, baudrate=19200, bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE, stopbits=serial.STOPBITS_ONE, timeout=2,
            write_timeout=2, xonxoff=False, rtscts=False, dsrdtr=False, exclusive=True)
        self.laser.dtr = self.laser.rts = False
        self.laser.port = port
        self.laser.open()
        pilas.verify_protocol(pilas.read_identity(self.laser))
        pilas.require_emission(self.laser)

    def prepare(self, point, directory):
        # Validate again at the hardware boundary, even for programmatic callers.
        target = check_position_mm(point.position_mm, self.settings.stage_channel)
        tune = pilas.percent(str(point.tune))
        if point.z_mm is not None:
            safe_z_mm(point.z_mm)
        self._open_laser()
        self.stop()
        if reference.read_node(self.kcu, self.settings.rb, "TRIG_ENABLE") != 0:
            raise RuntimeError("Trigger stop readback failed; refusing motion/TUNE changes")
        self._open_stage()
        current = self._position()
        if point.z_mm is not None:
            self._open_labjack()
            self.labjack.require_homed()  # Check both axes before either moves.
        if abs(current - target) > POSITION_STEP_MM:
            # _position() already required both axes homed and stationary.
            check_xy_move(self.settings.stage_channel, target,
                          x=self.stage.get_position(channel=AXIS_CHANNELS["x"]),
                          y=self.stage.get_position(channel=AXIS_CHANNELS["y"]))
            self.stage.move_to(target, channel=self.settings.stage_channel)
            self.stage.wait_move(channel=self.settings.stage_channel, timeout=30)
        actual = self._position()
        if abs(actual - target) > 0.001:
            raise RuntimeError(f"Stage position mismatch: requested {target}, read {actual}")
        z_state = {}
        if point.z_mm is not None:
            self.labjack.move_to(point.z_mm)
            self.labjack.require_homed()
            actual_z = self.labjack.get_position()
            if abs(actual_z - point.z_mm) > 0.001:
                raise RuntimeError(f"Lab jack position mismatch: requested {point.z_mm}, read {actual_z}")
            z_state = {"requested_z_mm": point.z_mm, "z_mm": actual_z}
        laser_state = pilas.apply_tune(self.laser, tune)  # read back mode/settings every point
        args = copy(self.args)
        args._output_dir = Path(directory)
        args._event_index = 0
        args._decode_probe_saved = False
        self.run_args = args
        self.df = self.df_factory()
        self.ensure_ready()
        state = {"requested_position_mm": target, "position_mm": actual, "tune": float(tune),
                 "time_unix": time.time(), **z_state}
        if laser_state is not None:
            # mState? fields (docs/pilas_tune.md): head temperature, measured trigger rate, TUNE.
            state.update(laser_mstate=list(laser_state), laser_head_temp_c=laser_state[10] / 100,
                         laser_ext_frequency_hz=laser_state[11], laser_tune_readback=laser_state[13] / 100)
        return state

    def count_triggers(self, seconds):
        """Self-trigger count of the enabled pixels; FIFO data are discarded unread."""
        self.stop()
        if reference.read_node(self.kcu, self.settings.rb, "TRIG_ENABLE") != 0:
            raise RuntimeError("Trigger stop readback failed; refusing to count")
        self.fifo.reset()
        self.ensure_ready()
        before = self.event_count()
        self.start()  # rechecks the laser port and axis locks
        began = time.monotonic()
        try:
            time.sleep(seconds)
        finally:
            self.stop()
            elapsed = time.monotonic() - began
        count = (self.event_count() - before) % 2**32
        self.fifo.reset()
        pilas.require_emission(self.laser)  # switched off mid-probe must not read as dark
        return count, elapsed

    def ensure_ready(self):
        reference.wait_for_trigger_ready(self.kcu, self.settings.rb,
            self.trigger_info["link"], self.trigger_info["trig_elink_enable"],
            timeout=self.args.trigger_ready_timeout, poll_interval=self.args.trigger_ready_poll,
            required=True)

    def reset(self):
        self.stop()
        self.fifo.reset()
        reference.reset_event_counter(self.kcu, self.settings.rb)
        self.pre_run_discarded_raw32_words = 0
        self.settle_fifo()

    def settle_fifo(self):
        # Configuration/late pipeline words can appear just after FIFO reset.
        # Drain these before starting the point; never mix them into its data.
        self.pre_run_discarded_raw32_words = getattr(self, "pre_run_discarded_raw32_words", 0)
        deadline = time.monotonic() + 1.
        empty_checks = 0
        while empty_checks < 2:
            if reference.read_node(self.kcu, self.settings.rb, "TRIG_ENABLE") != 0:
                raise RuntimeError("Triggers must stay stopped during pre-run FIFO settling")
            if self.fifo.get_occupancy() == 0:
                empty_checks += 1
            else:
                empty_checks = 0
                words = self.fifo.read_block(250, dispatch=True).value()
                self.pre_run_discarded_raw32_words += len(words)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("FIFO did not settle empty within one second before acquisition")
            if empty_checks < 2:
                time.sleep(min(.005, remaining))
        if self.pre_run_discarded_raw32_words:
            print(f"[DAQ] Pre-run stale FIFO drain: {self.pre_run_discarded_raw32_words} raw32 words (including block padding)", flush=True)

    def start(self):
        self._open_laser()  # Recheck connectivity immediately before enabling triggers.
        if self.labjack is not None:
            self._position()
            self.labjack.require_homed()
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
        for resource in (self.stage, self.laser, self.labjack):
            if resource is not None:
                try:
                    resource.close()
                except Exception as error:
                    errors.append(error)
        self.stage = self.laser = self.labjack = None
        if errors:
            if exc is not None:
                exc.add_note("Session cleanup errors: " + repr(errors))
            else:
                raise ExceptionGroup("Session cleanup failed", errors)
        return False
