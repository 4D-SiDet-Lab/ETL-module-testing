"""Acquisition must fail before hardware changes when PILAS is absent."""

import contextlib
import io
import re
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import pilas_controller as pilas
import dy_laser_self_trigger_standalone_v12 as legacy
from laser_daq.config import Settings, Point
from laser_daq.session import HardwareSession
from laser_daq.cli import main

BASELINE = str(Path(__file__).resolve().parents[1] /
    "results/667/2026-09-14-15-25-57/module_667_etroc_1_baseline_auto.yaml")


def port(device, serial=None, description="FT232R USB UART", vid=0x0403, pid=0x6001):
    return SimpleNamespace(device=device, serial_number=serial, description=description, vid=vid, pid=pid)


class LaserPresenceTests(unittest.TestCase):
    def test_absent_laser_and_missing_explicit_port(self):
        for configured in ("auto", "/dev/ttyUSB2"):
            with patch("serial.tools.list_ports.comports", return_value=[]), patch("serial.Serial") as opened:
                with self.assertRaisesRegex(RuntimeError, pilas.LASER_OFF_MESSAGE):
                    pilas.require_laser_port(configured)
                opened.assert_not_called()

    def test_discovery_follows_known_adapter_after_port_renumbering(self):
        devices = [port("/dev/ttyUSB0", "70117664", "APT Stepper", pid=0xFAF0),
                   port("/dev/ttyUSB1", "49123844", "APT Labjack", pid=0xFAF0),
                   port("/dev/ttyUSB3", "A505ZP7D")]
        with patch("serial.tools.list_ports.comports", return_value=devices):
            self.assertEqual(pilas.require_laser_port(), "/dev/ttyUSB3")
            with self.assertRaisesRegex(RuntimeError, "Thorlabs APT"):
                pilas.require_laser_port("/dev/ttyUSB1")
        with patch("serial.tools.list_ports.comports", return_value=devices[:2]):
            with self.assertRaisesRegex(RuntimeError, pilas.LASER_OFF_MESSAGE):
                pilas.require_laser_port()

    def test_unknown_adapter_requires_explicit_selection_and_ambiguity_fails(self):
        devices = [port("COM3", "unrecognized", "USB Serial Adapter")]
        with patch("serial.tools.list_ports.comports", return_value=devices):
            self.assertEqual(pilas.require_laser_port("COM3"), "COM3")
            with self.assertRaises(RuntimeError):
                pilas.require_laser_port()
        devices = [port("COM3", "A505ZP7D"), port("COM4", "BG01VUC3")]
        with patch("serial.tools.list_ports.comports", return_value=devices):
            with self.assertRaisesRegex(RuntimeError, "Multiple PILAS"):
                pilas.require_laser_port()

    def test_stable_by_id_path_matches_discovered_device(self):
        with tempfile.TemporaryDirectory() as root:
            device = Path(root) / "ttyUSB3"
            device.touch()
            stable = Path(root) / "laser"
            stable.symlink_to(device)
            with patch("serial.tools.list_ports.comports", return_value=[port(str(device), "A505ZP7D")]):
                self.assertEqual(pilas.require_laser_port(str(stable)), str(stable))

    def test_session_fails_before_board_connection_or_serial_open(self):
        session = HardwareSession(Settings(baseline_yaml=BASELINE))
        with patch("serial.tools.list_ports.comports", return_value=[]), \
                patch("serial.Serial") as serial, \
                patch("laser_daq.session.reference.connect_hardware") as board:
            with self.assertRaisesRegex(RuntimeError, pilas.LASER_OFF_MESSAGE):
                session.__enter__()
        board.assert_not_called()
        serial.assert_not_called()

    def test_disconnection_blocks_point_motion_and_trigger_start(self):
        session = HardwareSession(Settings(baseline_yaml=BASELINE))
        session.laser = Mock(port="/dev/ttyUSB2")
        session.rb = Mock()
        session.stage = Mock()
        with patch("serial.tools.list_ports.comports", return_value=[]):
            for action in (lambda: session.prepare(Point(46, 90), "/tmp"), session.start):
                with self.assertRaisesRegex(RuntimeError, pilas.LASER_OFF_MESSAGE):
                    action()
        session.stage.move_to.assert_not_called()
        session.rb.self_trig_start.assert_not_called()

    def test_emission_off_blocks_point_motion_trigger_start_and_probe_result(self):
        session = HardwareSession(Settings(baseline_yaml=BASELINE))
        session.laser = Mock(port="/dev/ttyUSB2")
        session.kcu, session.rb, session.fifo, session.stage = Mock(), Mock(), Mock(), Mock()
        session.ensure_ready = Mock()
        session.event_count = Mock(side_effect=[0, 500])
        off = (0, 0, 0, 1, 1, 0, 0, 1, 1, 100, 2231, 40009, 100, 9000, 0)
        with patch("laser_daq.session.pilas.require_laser_port"), \
                patch("laser_daq.session.pilas.state", return_value=off), \
                patch("laser_daq.session.reference.read_node", return_value=0):
            for action in (lambda: session.prepare(Point(46, 90), "/tmp"), session.start):
                with self.assertRaisesRegex(RuntimeError, re.escape(pilas.EMISSION_OFF_MESSAGE)):
                    action()
            session.start = Mock()  # emission switched off after a successful start
            with patch("laser_daq.session.time.sleep"), \
                    self.assertRaisesRegex(RuntimeError, re.escape(pilas.EMISSION_OFF_MESSAGE)):
                session.count_triggers(.2)
        session.stage.move_to.assert_not_called()
        session.rb.self_trig_start.assert_not_called()

    def test_legacy_acquisition_refuses_emission_off(self):
        for acquire in (legacy.acquire, legacy.acquire_scan_hitmap):
            board = Mock()
            with patch("pilas_controller.check_emission",
                       side_effect=RuntimeError(pilas.EMISSION_OFF_MESSAGE)):
                with self.assertRaisesRegex(RuntimeError, "emission button"):
                    acquire(board, None, 0, None, None, None,
                            SimpleNamespace(pilas_port="auto"), None, None)
            board.assert_not_called()

    def test_cli_exits_one_before_scan_or_output_and_dry_run_remains_offline(self):
        with tempfile.TemporaryDirectory() as root:
            output = Path(root) / "scan"
            argv = ["--baseline-yaml", BASELINE, "--output-dir", str(output),
                    "--position", "46", "--tune", "90"]
            with patch("serial.tools.list_ports.comports", return_value=[]), \
                    patch("laser_daq.cli.run_scan") as scan, \
                    contextlib.redirect_stderr(io.StringIO()) as error:
                with self.assertRaises(SystemExit) as stopped:
                    main(argv=argv)
                self.assertEqual(stopped.exception.code, 1)
                self.assertIn(pilas.LASER_OFF_MESSAGE, error.getvalue())
                scan.assert_not_called()
                self.assertFalse(output.exists())
            with patch("serial.tools.list_ports.comports") as discovery, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(argv=argv + ["--dry-run"]), 0)
            discovery.assert_not_called()

    def test_legacy_preflight_blocks_before_board_connection(self):
        with patch.object(legacy, "parse_args", return_value=SimpleNamespace(pilas_port="auto")), \
                patch("serial.tools.list_ports.comports", return_value=[]), \
                patch.object(legacy, "connect_hardware") as board:
            with self.assertRaisesRegex(SystemExit, pilas.LASER_OFF_MESSAGE):
                legacy.main()
        board.assert_not_called()

    def test_legacy_acquisition_functions_recheck_before_hardware_changes(self):
        for acquire in (legacy.acquire, legacy.acquire_scan_hitmap):
            board = Mock()
            with patch("serial.tools.list_ports.comports", return_value=[]):
                with self.assertRaisesRegex(RuntimeError, pilas.LASER_OFF_MESSAGE):
                    acquire(board, None, 0, None, None, None,
                            SimpleNamespace(pilas_port="auto"), None, None)
            self.assertEqual(board.mock_calls, [])


if __name__ == "__main__":
    unittest.main()
