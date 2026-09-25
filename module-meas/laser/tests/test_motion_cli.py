"""Offline motion regression tests; no hardware is opened."""
import contextlib
import io
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import dy_motion_v1 as motion
import dy_laser_self_trigger_standalone_v12 as acquisition
from motion_safety import positive_timeout


class MotionCliTests(unittest.TestCase):
    def test_discovery_handles_renumbering_and_ambiguity(self):
        adapter = SimpleNamespace(device="/dev/ttyUSB0", vid=0x0403,
                                  pid=0x6001, description="FT232R")
        stage = SimpleNamespace(device="/dev/ttyUSB2", vid=0x0403,
                                pid=0xFAF0, description="APT")
        with patch("serial.tools.list_ports.comports", return_value=[adapter, stage]):
            self.assertEqual(motion.resolve_motion_port("auto"), "/dev/ttyUSB2")
        for ports in ([adapter], [stage, stage]):
            with patch("serial.tools.list_ports.comports", return_value=ports):
                with self.assertRaisesRegex(RuntimeError, "Specify --port"):
                    motion.resolve_motion_port("auto")

    def test_explicit_port_skips_discovery(self):
        with patch("serial.tools.list_ports.comports") as ports:
            self.assertEqual(motion.resolve_motion_port("/dev/custom"), "/dev/custom")
            ports.assert_not_called()

    def test_move_timeout_requests_stop_and_closes(self):
        stage = Mock()
        stage.get_position.return_value = 49.0
        stage.wait_move.side_effect = TimeoutError("stuck")
        stage.get_status.return_value = ["homed"]
        devices = SimpleNamespace(Thorlabs=SimpleNamespace(KinesisMotor=Mock(return_value=stage)))
        with patch.dict(sys.modules, {"pylablib.devices": devices}), \
                patch.object(sys, "argv", ["motion", "--port", "/dev/fake", "--move", "49.5", "--timeout", "2"]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(TimeoutError):
                motion.main()
        stage.wait_move.assert_called_once_with(channel=1, timeout=2.0)
        stage.stop.assert_called_once_with(channel=1, sync=False)
        stage.close.assert_called_once()

    def test_unhomed_move_exits_without_motion(self):
        stage = Mock()
        stage.get_position.return_value = 49.0
        stage.get_status.return_value = ["enabled"]
        devices = SimpleNamespace(Thorlabs=SimpleNamespace(KinesisMotor=Mock(return_value=stage)))
        stderr = io.StringIO()
        with patch.dict(sys.modules, {"pylablib.devices": devices}), \
                patch.object(sys, "argv", ["motion", "--port", "/dev/fake", "--move", "49"]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as exc:
                motion.main()
        self.assertEqual(exc.exception.code, 1)
        self.assertIn("dy_motion_v1.py --home", stderr.getvalue())
        stage.move_to.assert_not_called()
        stage.home.assert_not_called()
        stage.stop.assert_not_called()
        stage.close.assert_called_once()

    def test_home_records_only_verified_success(self):
        for failure in (False, True):
            stage = Mock()
            stage.get_position.return_value = 0.0
            stage.get_status.return_value = ["homed"]
            if failure:
                stage.home.side_effect = TimeoutError("stuck")
            devices = SimpleNamespace(Thorlabs=SimpleNamespace(KinesisMotor=Mock(return_value=stage)))
            with patch.dict(sys.modules, {"pylablib.devices": devices}), \
                    patch.object(sys, "argv", ["motion", "--port", "/dev/fake", "--home"]), \
                    patch.object(motion, "record_home") as record, \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                if failure:
                    with self.assertRaises(TimeoutError):
                        motion.main()
                    self.assertEqual(record.call_count, 1)
                else:
                    motion.main()
                    self.assertEqual(record.call_count, 2)
                    self.assertIsInstance(record.call_args.args[1], str)
                self.assertEqual(record.call_args_list[0].args, (1, None))
            stage.close.assert_called_once()

    def test_inspect_never_moves_or_stops(self):
        stage = Mock()
        stage.get_position.return_value = 0.006
        stage.get_status_n.return_value = 0x80101000
        devices = SimpleNamespace(Thorlabs=SimpleNamespace(KinesisMotor=Mock(return_value=stage)))
        with patch.dict(sys.modules, {"pylablib.devices": devices}), \
                patch.object(sys, "argv", ["motion", "--port", "/dev/fake", "--inspect"]), \
                contextlib.redirect_stdout(io.StringIO()):
            motion.main()
        self.assertEqual(stage.get_velocity_parameters.call_count, 2)
        stage.get_homing_parameters.assert_called_once_with(channel=1)
        stage.get_limit_switch_parameters.assert_called_once_with(channel=1)
        stage.move_to.assert_not_called()
        stage.home.assert_not_called()
        stage.stop.assert_not_called()
        stage.close.assert_called_once()

    def test_parent_bounds_connection_hang_and_forwards_options(self):
        args = SimpleNamespace(move_y=49.5, motion_port="/dev/ttyUSB2",
                               motion_channel=2, motion_timeout=5.0)
        with patch.object(acquisition.subprocess, "run", side_effect=subprocess.TimeoutExpired("motion", 35)) as run:
            with self.assertRaisesRegex(RuntimeError, "Acquisition aborted"):
                acquisition.move_stage(args)
        command = run.call_args.args[0]
        self.assertIn("-u", command)
        self.assertEqual(command[-6:], ["--port", "/dev/ttyUSB2", "--channel", "2", "--timeout", "5.0"])
        self.assertEqual(run.call_args.kwargs["timeout"], 35.0)

    def test_timeout_must_be_finite_and_positive(self):
        import argparse
        for value in ("0", "-1", "nan", "inf"):
            with self.assertRaises(argparse.ArgumentTypeError):
                positive_timeout(value)


if __name__ == "__main__":
    unittest.main()
