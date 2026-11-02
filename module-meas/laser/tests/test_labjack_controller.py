"""APT protocol and motion safety regressions; no real hardware is opened."""

import contextlib
import io
import json
import struct
import unittest
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import labjack_controller as labjack
from dy_motion_v1 import resolve_motion_port


def packet(message, data=b"", parameter=0):
    if data:
        return struct.pack("<HHBB", message, len(data), 0x81, 0x50) + data
    return struct.pack("<HBBBB", message, parameter, 0, 1, 0x50)


def identity(model="MLJ050"):
    data = bytearray(84)
    struct.pack_into("<I", data, 0, 49123844)
    data[4:12] = model.encode().ljust(8, b"\x00")
    return packet(0x0006, data)


def status(bits=labjack.HOMED | labjack.ENABLED):
    return packet(0x042A, struct.pack("<HI", 1, bits))


def position(mm, scale=409600):
    return packet(0x0412, struct.pack("<Hi", 1, round(mm * scale)))


def completed(channel=1):
    return packet(0x0464, struct.pack("<Hiii", channel, 0, 0, 0))


class FakeSerial:
    def __init__(self, incoming):
        self.incoming = bytearray(incoming)
        self.writes = []
        self.closed = False
        self.cts = True

    def open(self):
        pass

    def close(self):
        self.closed = True

    def reset_input_buffer(self):
        pass

    def reset_output_buffer(self):
        pass

    def write(self, payload):
        self.writes.append(payload)
        return len(payload)

    def read(self, size):
        # Exercise reads split across USB transfers.
        size = min(size, 3)
        data = self.incoming[:size]
        del self.incoming[:size]
        return bytes(data)


class LabJackTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        history = patch("labjack_homing.HOMING_FILE", Path(temporary.name) / "home.json")
        history.start()
        self.addCleanup(history.stop)

    def connect(self, incoming):
        serial = FakeSerial(incoming)
        with patch("serial.Serial", return_value=serial):
            jack = labjack.LabJack("/dev/fake")
        self.addCleanup(jack.close)
        return jack, serial

    def test_discovery_keeps_stepper_and_labjack_separate(self):
        stage = SimpleNamespace(device="/dev/ttyUSB2", vid=0x0403, pid=0xFAF0,
                                description="APT Stepper Motor Controller", serial_number="70117664")
        jack = SimpleNamespace(device="/dev/ttyUSB0", vid=0x0403, pid=0xFAF0,
                               description="APT Labjack", serial_number="49123844")
        with patch("serial.tools.list_ports.comports", return_value=[stage, jack]):
            self.assertEqual(labjack.resolve_port(), jack.device)
            self.assertEqual(resolve_motion_port("auto"), stage.device)
        for ports in ([stage], [jack, jack], []):
            with patch("serial.tools.list_ports.comports", return_value=ports):
                with self.assertRaisesRegex(RuntimeError, "Specify --port"):
                    labjack.resolve_port()

    def test_inspection_sends_only_read_queries(self):
        jack, serial = self.connect(identity() + status() + position(12.5))
        result = jack.inspect()
        self.assertEqual(result["position_mm"], 12.5)
        self.assertTrue(result["homed"])
        self.assertEqual([struct.unpack_from("<H", p)[0] for p in serial.writes],
                         [0x0005, 0x0429, 0x0411])

    def test_connection_uses_apt_hardware_flow_control_and_settles(self):
        serial = FakeSerial(identity())
        with patch("serial.Serial", return_value=serial) as factory, \
                patch.object(serial, "reset_input_buffer") as purge_rx, \
                patch.object(serial, "reset_output_buffer") as purge_tx, \
                patch.object(labjack.time, "sleep") as settle:
            with labjack.LabJack("/dev/fake"):
                pass
        self.assertTrue(factory.call_args.kwargs["rtscts"])
        self.assertEqual(factory.call_args.kwargs["baudrate"], 115200)
        self.assertTrue(serial.rts)
        purge_rx.assert_called_once()
        purge_tx.assert_called_once()
        self.assertEqual(settle.call_args_list, [unittest.mock.call(0.05)] * 2)

    def test_metric_mlj150_identity_and_position_conversion(self):
        for model in ("MLJ150", "MLJ150/M"):
            jack, serial = self.connect(identity(model) + status()
                                        + position(12.5, scale=1228800))
            self.assertEqual(jack.steps_per_mm, 1228800)
            self.assertEqual(jack.inspect()["position_mm"], 12.5)
            # Identity request is independent of the physical mounting variant.
            self.assertEqual(serial.writes[0], bytes.fromhex("05 00 00 00 50 01"))

    def test_captured_mlj150_readback_after_power_cycle(self):
        capture = json.loads((Path(__file__).parent / "fixtures" /
                              "labjack_mlj150_readback.json").read_text())
        replies = capture["replies"]
        incoming = b"".join(packet(message, bytes.fromhex(replies[name])) for name, message in
                            (("identity", 0x0006), ("status", 0x042A), ("position", 0x0412)))
        jack, serial = self.connect(incoming)
        result = jack.inspect()
        self.assertEqual(result["model"], "MLJ150")
        self.assertEqual(result["serial"], 49123844)
        self.assertEqual(result["status"], "0x80001001")
        self.assertTrue(result["enabled"])
        self.assertFalse(result["fault"])
        self.assertFalse(result["homed"])
        self.assertFalse(result["moving"])
        self.assertAlmostEqual(result["position_mm"], -18130 / 1228800)
        self.assertEqual(len(serial.writes), 3)

    def test_short_fault_reports_raw_packet_without_inventing_cause(self):
        serial = FakeSerial(packet(0x0080))
        with patch("serial.Serial", return_value=serial):
            with self.assertRaisesRegex(RuntimeError, "specific cause unavailable") as error:
                labjack.LabJack("/dev/fake")
        self.assertIn("waiting for 0x0006", str(error.exception))
        self.assertIn("raw=80 00 00 00 01 50", str(error.exception))
        self.assertTrue(serial.closed)

    def test_rich_fault_decodes_request_code_and_notes(self):
        data = struct.pack("<HH", 5, 4) + b"Hardware Time Out Error".ljust(64, b"\x00")
        serial = FakeSerial(packet(0x0081, data))
        with patch("serial.Serial", return_value=serial):
            with self.assertRaisesRegex(RuntimeError, "request=0x0005, code=0x0004, notes='Hardware Time Out Error'"):
                labjack.LabJack("/dev/fake")
        self.assertTrue(serial.closed)

    def test_debug_logs_packets_without_adding_commands(self):
        serial = FakeSerial(identity() + status() + position(0))
        stderr = io.StringIO()
        with patch("serial.Serial", return_value=serial), contextlib.redirect_stderr(stderr):
            with labjack.LabJack("/dev/fake", debug=True) as jack:
                jack.inspect()
        self.assertIn("APT TX: 05 00 00 00 50 01", stderr.getvalue())
        self.assertIn("APT RX: 06 00 54 00 81 50", stderr.getvalue())
        self.assertEqual(len(serial.writes), 3)

    def test_independent_diagnostics_continue_after_identity_fault_and_close(self):
        from unittest.mock import Mock
        device = Mock()
        device.instr.instr = SimpleNamespace(rts=False, cts=True)
        device.recv_comm.side_effect = [SimpleNamespace(messageID=0x0080),
                                    SimpleNamespace(messageID=0x042A),
                                    SimpleNamespace(messageID=0x0412)]
        devices = SimpleNamespace(Thorlabs=SimpleNamespace(BasicKinesisDevice=Mock(return_value=device)))
        with patch.dict("sys.modules", {"pylablib.devices": devices}), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(labjack.main(["--port", "/dev/fake", "--diagnose"]), 1)
        self.assertIn("expected 0x0006, received 0x0080", output.getvalue())
        self.assertEqual(device.send_comm.call_args_list, [
            unittest.mock.call(0x0005, param1=0),
            unittest.mock.call(0x0429, param1=1),
            unittest.mock.call(0x0411, param1=1)])
        device.close.assert_called_once()
        self.assertTrue(device.instr.instr.rts)

    def test_independent_diagnostics_continue_after_timeout(self):
        from unittest.mock import Mock
        device = Mock()
        device.recv_comm.side_effect = [TimeoutError("no identity"),
                                    SimpleNamespace(messageID=0x042A),
                                    SimpleNamespace(messageID=0x0412)]
        devices = SimpleNamespace(Thorlabs=SimpleNamespace(BasicKinesisDevice=Mock(return_value=device)))
        with patch.dict("sys.modules", {"pylablib.devices": devices}), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(labjack.diagnose("/dev/fake"), 1)
        self.assertEqual(device.send_comm.call_count, 3)
        device.close.assert_called_once()

    def test_fault_and_unknown_identity_close_without_control(self):
        for incoming, message in ((packet(0x0080), "APT fault"),
                                  (identity("BSC203"), "Unsupported"), (b"", "No APT response")):
            serial = FakeSerial(incoming)
            with patch("serial.Serial", return_value=serial):
                with self.assertRaisesRegex((RuntimeError, TimeoutError), message):
                    labjack.LabJack("/dev/fake", timeout=0.01)
            self.assertTrue(serial.closed)
            self.assertEqual(len(serial.writes), 1)

    def test_move_requires_homed_enabled_stationary_fault_free(self):
        for bits in (labjack.ENABLED, labjack.HOMED,
                     labjack.ENABLED | labjack.HOMED | 0x10,
                     labjack.ENABLED | labjack.HOMED | 0x4000,
                     labjack.ENABLED | labjack.HOMED | 0x1000000):
            jack, serial = self.connect(identity() + status(bits))
            with self.assertRaises(RuntimeError):
                jack.move_to(10)
            self.assertEqual(len(serial.writes), 2)

    def test_move_scale_completion_and_home_parameters_preserved(self):
        home = struct.pack("<HHHii", 1, 2, 1, 1000, 2000)
        for model, scale in labjack.STEPS_PER_MM.items():
            incoming = (identity(model) + status() + position(0, scale)
                        + packet(0x0442, home) + completed()
                        + status() + position(10, scale))
            jack, serial = self.connect(incoming)
            self.assertEqual(jack.move_to(10), 10)
            self.assertIn(struct.pack("<HHBB", 0x0440, 14, 0xD0, 1) + home, serial.writes)
            self.assertIn(struct.pack("<HHBBHi", 0x0453, 6, 0xD0, 1, 1, 10 * scale), serial.writes)

    def test_motion_timeout_or_fault_sends_stop(self):
        home = struct.pack("<HHHii", 1, 2, 1, 1000, 2000)
        for end in (b"", packet(0x0080)):
            jack, serial = self.connect(identity() + status() + position(0)
                                        + packet(0x0442, home) + end)
            with self.assertRaises((RuntimeError, TimeoutError)):
                jack.move_to(10, timeout=0.01)
            self.assertEqual(serial.writes[-1], struct.pack("<HBBBB", 0x0465, 1, 2, 0x50, 1))

    def test_home_verifies_homed_and_stop_can_stop_unhomed(self):
        home = struct.pack("<HHHii", 1, 2, 1, 1000, 2000)
        jack, serial = self.connect(identity() + status(labjack.ENABLED)
                                   + packet(0x0442, home) + packet(0x0444, parameter=1)
                                   + status() + position(0))
        self.assertEqual(jack.home(), 0)
        self.assertIn(struct.pack("<HBBBB", 0x0443, 1, 0, 0x50, 1), serial.writes)
        jack, serial = self.connect(identity() + status(labjack.ENABLED))
        jack.stop()
        self.assertEqual(struct.unpack_from("<H", serial.writes[1])[0], 0x0465)

    def test_invalid_target_rejected_before_opening(self):
        for target in ("-1", "50.1", "nan", "inf"):
            with patch("serial.Serial") as serial, contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    labjack.main(["--move", target])
                serial.assert_not_called()

    def test_invalid_channel_and_oversized_packet_fail(self):
        bad_status = packet(0x042A, struct.pack("<HI", 2, labjack.HOMED))
        jack, _ = self.connect(identity() + bad_status)
        with self.assertRaisesRegex(RuntimeError, "Invalid channel"):
            jack.get_status()
        serial = FakeSerial(struct.pack("<HHBB", 6, 1025, 0x81, 0x50))
        with patch("serial.Serial", return_value=serial):
            with self.assertRaisesRegex(RuntimeError, "Oversized"):
                labjack.LabJack("/dev/fake")
        self.assertTrue(serial.closed)

    def test_invalid_completions_request_stop(self):
        home = struct.pack("<HHHii", 1, 2, 1, 1000, 2000)
        for end in (completed(channel=2), packet(0x0464, b"\x01\x00"), packet(0x0464)):
            jack, serial = self.connect(identity() + status() + position(0)
                                        + packet(0x0442, home) + end)
            with self.assertRaisesRegex(RuntimeError, "Invalid APT move completion"):
                jack.move_to(10)
            self.assertEqual(struct.unpack_from("<H", serial.writes[-1])[0], 0x0465)
        jack, serial = self.connect(identity() + status(labjack.ENABLED)
                                    + packet(0x0442, home) + packet(0x0444, parameter=2))
        with self.assertRaisesRegex(RuntimeError, "Invalid APT home completion"):
            jack.home()
        self.assertEqual(struct.unpack_from("<H", serial.writes[-1])[0], 0x0465)

    def test_position_mismatch_requests_stop(self):
        home = struct.pack("<HHHii", 1, 2, 1, 1000, 2000)
        jack, serial = self.connect(identity() + status() + position(0)
                                    + packet(0x0442, home) + completed()
                                    + status() + position(9))
        with self.assertRaisesRegex(RuntimeError, "position mismatch"):
            jack.move_to(10)
        self.assertEqual(struct.unpack_from("<H", serial.writes[-1])[0], 0x0465)

    def test_noop_move_does_not_send_motion_or_settings(self):
        jack, serial = self.connect(identity() + status() + position(10))
        self.assertEqual(jack.move_to(10), 10)
        self.assertEqual([struct.unpack_from("<H", p)[0] for p in serial.writes],
                         [0x0005, 0x0429, 0x0411])

    def test_invalid_api_timeout_sends_no_queries_or_motion(self):
        jack, serial = self.connect(identity())
        for method, args in ((jack.home, ()), (jack.move_to, (10,)), (jack.stop, ())):
            for timeout in (0, -1, float("nan"), float("inf")):
                with self.assertRaises(labjack.argparse.ArgumentTypeError):
                    method(*args, timeout=timeout)
        self.assertEqual(len(serial.writes), 1)

    def test_stop_response_wait_uses_remaining_deadline(self):
        jack, serial = self.connect(identity())
        # A missing status response must use the stop timeout, not the default 3s.
        with patch.object(jack, "get_status", side_effect=TimeoutError("no status")) as read:
            with self.assertRaises(TimeoutError):
                jack.stop(timeout=0.01)
        self.assertGreater(read.call_args.kwargs["timeout"], 0)
        self.assertLessEqual(read.call_args.kwargs["timeout"], 0.01)
        self.assertEqual(struct.unpack_from("<H", serial.writes[-1])[0], 0x0465)

    def test_unsolicited_status_does_not_mask_completion(self):
        home = struct.pack("<HHHii", 1, 2, 1, 1000, 2000)
        jack, _ = self.connect(identity() + status() + position(0)
                               + packet(0x0442, home) + packet(0x0481, bytes(14))
                               + completed() + status() + position(10))
        self.assertEqual(jack.move_to(10), 10)


if __name__ == "__main__":
    unittest.main()
