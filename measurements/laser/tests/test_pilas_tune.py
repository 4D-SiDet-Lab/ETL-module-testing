"""Offline serial regressions; never connect to equipment."""
import contextlib
from decimal import Decimal
import io
import os
import unittest
from unittest.mock import patch

import pilas_controller as pilas


class Port:
    in_waiting = 0

    def __init__(self, replies):
        self.replies = iter(replies)
        self.writes = []

    def write(self, payload):
        self.writes.append(payload)
        return len(payload)

    def read_until(self, *args, **kwargs):
        return next(self.replies)


def state_reply(tune=8610, mode=0, emission=1):
    return f"0 {emission} 0 1 1 {mode} 0 1 1 100 2231 495 100 {tune} 0\r\n".encode()


class PilasTests(unittest.TestCase):
    def setUp(self):
        self.output = contextlib.redirect_stdout(io.StringIO())
        self.output.__enter__()
        self.addCleanup(self.output.__exit__, None, None, None)

    def test_both_observed_firmwares(self):
        for suffix in ("AEb", "AEe"):
            pilas.verify_protocol(f"software version: SW.PiLas.V1.1.{suffix}\r\n")

    def test_unknown_firmware_is_rejected(self):
        with self.assertRaises(RuntimeError):
            pilas.verify_protocol("unknown\r\n")

    def test_emission_button_off_is_refused(self):
        pilas.require_emission(Port([state_reply(emission=1)]))
        with self.assertRaisesRegex(RuntimeError, "emission button is not on"):
            pilas.require_emission(Port([state_reply(emission=0)]))
        with self.assertRaisesRegex(RuntimeError, "Invalid emission"):
            pilas.require_emission(Port([state_reply(emission=2)]))

    def test_software_never_switches_emission(self):
        # Turning the laser on must stay a physical action (docs/pilas_tune.md).
        for command in ("ld=1", "ld=0", "LD=1", " ld =1", "cw=1", "cw=0"):
            port = Port([b"done\r\n"])
            with self.assertRaisesRegex(PermissionError, "never by software"):
                pilas.exchange(port, command)
            self.assertEqual(port.writes, [])
        for query in ("ld?", "cw?", "mState?"):
            port = Port([b"1\r\n"])
            pilas.exchange(port, query)
            self.assertEqual(port.writes, [f"{query}\r".encode()])

    def test_check_emission_opens_verifies_and_always_closes(self):
        from unittest.mock import Mock
        for emission in (1, 0):
            port = Port([state_reply(emission=emission)])
            port.close = Mock()
            with patch.object(pilas, "require_laser_port", return_value="/dev/laser") as visible, \
                    patch.object(pilas, "open_port", return_value=port) as opened, \
                    patch.object(pilas, "read_identity",
                                 return_value="software version: SW.PiLas.V1.1.AEb\r\n"):
                if emission:
                    pilas.check_emission("auto")
                else:
                    with self.assertRaisesRegex(RuntimeError, "emission button is not on"):
                        pilas.check_emission("auto")
            visible.assert_called_once_with("auto")
            opened.assert_called_once_with("/dev/laser")
            port.close.assert_called_once()
            self.assertEqual(port.writes, [b"mState?\r"])  # read-only

    def test_apply_scales_and_readback(self):
        port = Port([state_reply(), b"done\r\n", state_reply(8620)])
        pilas.apply_tune(port, Decimal("86.2"))
        self.assertEqual(port.writes, [b"mState?\r", b"tune=0862\r", b"mState?\r"])

    def test_auto_switches_before_tune(self):
        port = Port([state_reply(mode=1), b"done\r\n", state_reply(),
                     b"done\r\n", state_reply(8620)])
        pilas.apply_tune(port, Decimal("86.2"))
        self.assertEqual(port.writes, [b"mState?\r", b"tm=0\r", b"mState?\r",
                                       b"tune=0862\r", b"mState?\r"])

    def test_same_tune_still_switches_to_manual(self):
        port = Port([state_reply(mode=1), b"done\r\n", state_reply()])
        pilas.apply_tune(port, Decimal("86.1"))
        self.assertEqual(port.writes, [b"mState?\r", b"tm=0\r", b"mState?\r"])

    def test_failed_mode_change_prevents_tune(self):
        for replies in ([state_reply(mode=1), b"error\r\n"],
                        [state_reply(mode=1), b"done\r\n", state_reply(mode=1)]):
            port = Port(replies)
            with self.assertRaises(RuntimeError):
                pilas.apply_tune(port, Decimal("86.2"))
            self.assertFalse(any(cmd.startswith(b"tune=") for cmd in port.writes))

    def test_explicit_modes_and_noop(self):
        for mode, old, new in (("auto", 0, 1), ("manual", 1, 0)):
            port = Port([state_reply(mode=old), b"done\r\n", state_reply(mode=new)])
            pilas.set_mode(port, mode)
            self.assertEqual(port.writes, [b"mState?\r", f"tm={new}\r".encode(), b"mState?\r"])
            port = Port([state_reply(mode=new)])
            pilas.set_mode(port, mode)
            self.assertEqual(port.writes, [b"mState?\r"])

    def test_invalid_tune_never_contacts_controller(self):
        for value in ("-1", "100.1", "0.01", "NaN", "Infinity"):
            port = Port([])
            with self.assertRaises(pilas.argparse.ArgumentTypeError):
                pilas.apply_tune(port, value)
            self.assertEqual(port.writes, [])

    def test_bad_reply_never_retries(self):
        port = Port([state_reply(), b""])
        with self.assertRaises(RuntimeError):
            pilas.apply_tune(port, Decimal("86.2"))
        self.assertEqual(port.writes, [b"mState?\r", b"tune=0862\r"])

    def test_wrong_readback_fails(self):
        port = Port([state_reply(), b"done\r\n", state_reply()])
        with self.assertRaises(RuntimeError):
            pilas.apply_tune(port, Decimal("86.2"))

    def test_cli_ports_and_identity(self):
        import serial
        for device in ("/dev/ttyUSB1", "/dev/serial/by-id/example", "/dev/cu.usbserial", "COM3"):
            with patch.dict(os.environ, {"PILAS_PORT": "COM9"}), patch.object(serial, "Serial") as factory, patch.object(pilas, "read_identity", return_value="unknown\r\n"):
                self.assertEqual(pilas.main(["--identity", "--port", device]), 0)
                self.assertEqual(factory.return_value.port, device)
                factory.return_value.close.assert_called_once()
        with patch.dict(os.environ, {"PILAS_PORT": "COM9"}), patch.object(serial, "Serial") as factory, patch.object(pilas, "read_identity", return_value="unknown\r\n"):
            self.assertEqual(pilas.main(["--identity"]), 0)
            self.assertEqual(factory.return_value.port, "COM9")

    def test_cli_apply_regression(self):
        import serial
        with patch.object(serial, "Serial"), patch.object(pilas, "read_identity", return_value="software version: SW.PiLas.V1.1.AEb\r\n"), patch.object(pilas, "state", side_effect=[tuple(map(int, state_reply().split())), tuple(map(int, state_reply(8620).split()))]), patch.object(pilas, "exchange", return_value="done"):
            self.assertEqual(pilas.main(["--port", "COM3", "--tune", "86.2"]), 0)

    def test_listing_does_not_open_ports(self):
        import serial
        with patch.object(serial, "Serial") as factory:
            with patch("serial.tools.list_ports.comports", return_value=[]):
                self.assertEqual(pilas.main(["--list-ports"]), 0)
            factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
