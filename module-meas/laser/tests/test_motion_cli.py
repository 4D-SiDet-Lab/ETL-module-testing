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
from laser_homing import MAX_VELOCITY_RAW


def configured(max_velocity=MAX_VELOCITY_RAW):
    return SimpleNamespace(min_velocity=0, acceleration=3875, max_velocity=max_velocity)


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
        stage.get_status.return_value = ["homed", "enabled"]
        stage.get_velocity_parameters.return_value = configured()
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

    def test_unhomed_x_axis_move_exits_without_motion(self):
        stage = Mock()
        stage.get_position.return_value = 10.0
        stage.get_status.side_effect = lambda channel: ["homed"] if channel == 1 else ["enabled"]
        devices = SimpleNamespace(Thorlabs=SimpleNamespace(KinesisMotor=Mock(return_value=stage)))
        stderr = io.StringIO()
        with patch.dict(sys.modules, {"pylablib.devices": devices}), \
                patch.object(sys, "argv", ["motion", "--port", "/dev/fake", "--axis", "x", "--move", "10"]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as exc:
                motion.main()
        self.assertEqual(exc.exception.code, 1)
        self.assertIn("X stage (channel 2)", stderr.getvalue())
        self.assertIn("dy_motion_v1.py --home --channel 2", stderr.getvalue())
        stage.move_to.assert_not_called()
        stage.home.assert_not_called()
        stage.close.assert_called_once()

    def test_keep_out_corner_blocks_move(self):
        for argv, x, y, homed in ((["--move", "95"], 60.0, 10.0, (1, 2)),
                                  (["--axis", "x", "--move", "92"], 10.0, 80.0, (1, 2)),
                                  (["--move", "10"], 60.0, 10.0, (1,))):  # X not homed
            stage = Mock()
            stage.get_position.side_effect = lambda channel: {1: y, 2: x}[channel]
            stage.get_status.side_effect = lambda channel: (["homed", "enabled"] if channel in homed
                                                             else ["enabled"])
            stage.get_velocity_parameters.return_value = configured()
            devices = SimpleNamespace(Thorlabs=SimpleNamespace(KinesisMotor=Mock(return_value=stage)))
            stderr = io.StringIO()
            with self.subTest(argv=argv), patch.dict(sys.modules, {"pylablib.devices": devices}), \
                    patch.object(sys, "argv", ["motion", "--port", "/dev/fake", *argv]), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
                with self.assertRaises(SystemExit) as exc:
                    motion.main()
                self.assertEqual(exc.exception.code, 1)
                self.assertRegex(stderr.getvalue(), "keep-out corner|not currently homed")
                stage.move_to.assert_not_called()
                stage.stop.assert_not_called()
                stage.close.assert_called_once()

    def test_x_axis_homes_channel_2(self):
        stage = Mock()
        stage.get_position.return_value = 0.0
        stage.get_status.return_value = ["homed", "enabled"]
        devices = SimpleNamespace(Thorlabs=SimpleNamespace(KinesisMotor=Mock(return_value=stage)))
        with patch.dict(sys.modules, {"pylablib.devices": devices}), \
                patch.object(sys, "argv", ["motion", "--port", "/dev/fake", "--axis", "x", "--home"]), \
                patch.object(motion, "record_home") as record, \
                contextlib.redirect_stdout(io.StringIO()):
            stage.get_velocity_parameters.return_value = configured()
            motion.main()
        stage.home.assert_called_once_with(channel=2, timeout=60.0, force=True)
        stage.setup_velocity.assert_called_once_with(max_velocity=MAX_VELOCITY_RAW, channel=2, scale=False)
        self.assertEqual(record.call_args_list[0].args, (2, None))
        self.assertEqual(record.call_args.args[0], 2)

    def test_axis_and_channel_are_exclusive(self):
        with patch.object(sys, "argv", ["motion", "--axis", "x", "--channel", "1", "--inspect"]), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                motion.main()

    def test_slow_power_on_velocity_blocks_move(self):
        stage = Mock()
        stage.get_position.return_value = 0.0
        stage.get_status.return_value = ["homed", "enabled"]
        stage.get_velocity_parameters.return_value = configured(1280)
        devices = SimpleNamespace(Thorlabs=SimpleNamespace(KinesisMotor=Mock(return_value=stage)))
        stderr = io.StringIO()
        with patch.dict(sys.modules, {"pylablib.devices": devices}), \
                patch.object(sys, "argv", ["motion", "--port", "/dev/fake", "--move", "1"]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit):
                motion.main()
        self.assertIn("not 5 mm/s", stderr.getvalue())
        self.assertIn("--home --channel 1", stderr.getvalue())
        stage.get_velocity_parameters.assert_called_with(channel=1, scale=False)
        stage.move_to.assert_not_called()
        stage.setup_velocity.assert_not_called()

    def test_home_not_recorded_if_velocity_readback_wrong(self):
        stage = Mock()
        stage.get_position.return_value = 0.0
        stage.get_status.return_value = ["homed", "enabled"]
        stage.get_velocity_parameters.return_value = configured(1280)
        devices = SimpleNamespace(Thorlabs=SimpleNamespace(KinesisMotor=Mock(return_value=stage)))
        with patch.dict(sys.modules, {"pylablib.devices": devices}), \
                patch.object(sys, "argv", ["motion", "--port", "/dev/fake", "--home"]), \
                patch.object(motion, "record_home") as record, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "max velocity"):
                motion.main()
        self.assertEqual([c.args for c in record.call_args_list], [(1, None)])
        stage.stop.assert_called_once_with(channel=1, sync=False)

    def test_disabled_channel_blocks_move_and_home(self):
        for action in (["--move", "1"], ["--home"]):
            stage = Mock()
            stage.get_position.return_value = 0.0
            stage.get_status.return_value = ["homed", "tracking", "digio1"]  # front-panel channel off
            stage.get_velocity_parameters.return_value = configured()
            devices = SimpleNamespace(Thorlabs=SimpleNamespace(KinesisMotor=Mock(return_value=stage)))
            stderr = io.StringIO()
            with patch.dict(sys.modules, {"pylablib.devices": devices}), \
                    patch.object(sys, "argv", ["motion", "--port", "/dev/fake", "--axis", "x", *action]), \
                    patch.object(motion, "record_home") as record, \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
                with self.assertRaises(SystemExit) as exc:
                    motion.main()
            self.assertEqual(exc.exception.code, 1)
            self.assertIn("X stage (channel 2) is not enabled", stderr.getvalue())
            record.assert_not_called()  # the saved home is kept when nothing moved
            stage.move_to.assert_not_called()
            stage.home.assert_not_called()
            stage.setup_homing.assert_not_called()
            stage.close.assert_called_once()

    def test_home_records_only_verified_success(self):
        for failure in (False, True):
            stage = Mock()
            stage.get_position.return_value = 0.0
            stage.get_status.return_value = ["homed", "enabled"]
            stage.get_velocity_parameters.return_value = configured()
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

    def run_inspect(self, *extra):
        stage = Mock()
        stage.get_position.return_value = 0.006
        stage.get_status_n.return_value = 0x80101000
        devices = SimpleNamespace(Thorlabs=SimpleNamespace(KinesisMotor=Mock(return_value=stage)))
        stdout = io.StringIO()
        with patch.dict(sys.modules, {"pylablib.devices": devices}), \
                patch.object(sys, "argv", ["motion", "--port", "/dev/fake", "--inspect", *extra]), \
                contextlib.redirect_stdout(stdout):
            motion.main()
        stage.move_to.assert_not_called()
        stage.home.assert_not_called()
        stage.stop.assert_not_called()
        stage.setup_velocity.assert_not_called()
        stage.close.assert_called_once()
        return stage, stdout.getvalue()

    def test_inspect_reads_both_axes_without_raw(self):
        stage, out = self.run_inspect()
        self.assertEqual([c.kwargs["channel"] for c in stage.get_homing_parameters.call_args_list], [2, 1])
        self.assertIn("X stage (channel 2)", out)
        self.assertIn("Y stage (channel 1)", out)
        self.assertNotIn("Raw", out)
        stage.get_status_n.assert_not_called()

    def test_inspect_verbose_adds_raw(self):
        stage, out = self.run_inspect("--verbose")
        self.assertEqual(out.count("Raw status: 0x80101000"), 2)
        self.assertEqual(stage.get_velocity_parameters.call_count, 4)

    def test_inspect_single_axis(self):
        stage, out = self.run_inspect("--axis", "x")
        stage.get_homing_parameters.assert_called_once_with(channel=2)
        self.assertNotIn("Y stage", out)

    def test_verbose_requires_inspect(self):
        with patch.object(sys, "argv", ["motion", "--port", "/dev/fake", "--move", "1", "--verbose"]), \
                contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                motion.main()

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
