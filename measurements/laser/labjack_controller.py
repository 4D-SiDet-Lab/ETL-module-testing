#!/usr/bin/env python3
"""Thorlabs APT lab jack control. Importing this module opens no hardware."""

import argparse
import math
import os
import struct
import sys
import time

from motion_safety import positive_timeout
from labjack_homing import record_home, home_timestamp


# Nominal microsteps/mm; see docs/labjack.md for manufacturer references.
STEPS_PER_MM = {"MLJ050": 409600, "MLJ150": 1228800, "MLJ150/M": 1228800}
MOVING = 0x10 | 0x20 | 0x40 | 0x80 | 0x200
HOMED = 0x400
ENABLED = 0x80000000
FAULTS = 0x4000 | 0x8000 | 0x10000 | 0x20000 | 0x40000 | 0x80000 | 0x1000000 | 0x2000000 | 0x4000000 | 0x8000000 | 0x40000000
EVENTS = {0x0444, 0x0464, 0x0466, 0x0481, 0x0491}


def position_mm(value):
    value = float(value)
    if not math.isfinite(value) or not 0 <= value <= 50:
        raise argparse.ArgumentTypeError("Lab jack position must be finite and in 0..50 mm")
    return value


def resolve_port(port="auto"):
    if port != "auto":
        return port
    from serial.tools import list_ports

    ports = list(list_ports.comports())
    candidates = [p.device for p in ports if p.vid == 0x0403 and p.pid == 0xFAF0
                  and ("labjack" in p.description.lower().replace(" ", "")
                       or (p.serial_number or "").startswith("49"))]
    if len(candidates) != 1:
        available = ", ".join(f"{p.device} ({p.description})" for p in ports) or "none"
        raise RuntimeError(f"Expected one APT lab jack, found {len(candidates)}. "
                           f"Specify --port. Available ports: {available}")
    return candidates[0]


class LabJack:
    """Single-channel APT serial controller, independent of PILAS and DAQ.

    Positions are nominal travel from home, not platform height above the table.
    No device-specific calibration file is applied.
    """

    def __init__(self, port="auto", timeout=3.0, debug=False):
        import serial

        self.timeout = positive_timeout(timeout)
        self.debug = debug
        self.port = resolve_port(port)
        self.serial = serial.Serial(port=None, baudrate=115200, timeout=self.timeout,
                                    write_timeout=self.timeout, rtscts=True, exclusive=True)
        try:
            self.serial.rts = True
            self.serial.port = self.port
            self.serial.open()
            # Allow the FTDI interface to settle before and after purging it.
            time.sleep(0.05)
            self.serial.reset_input_buffer()
            self.serial.reset_output_buffer()
            time.sleep(0.05)
            # Keep RTS asserted: deasserting it suppressed all replies on the
            # attached MLJ150/M. Do not reuse the stage's RTS cycling sequence.
            self.serial.rts = True
            if self.debug:
                print(f"APT serial: port={self.port}, baud=115200, RTS/CTS=True, "
                      f"RTS={self.serial.rts}, CTS={self.serial.cts}", file=sys.stderr)
            data = self._query(0x0005, 0x0006, channel=0)
            if len(data) < 84:
                raise RuntimeError("Incomplete APT hardware identity")
            self.serial_number = struct.unpack_from("<I", data)[0]
            self.model = data[4:12].decode("ascii").strip("\x00 ")
            if self.model not in STEPS_PER_MM:
                raise RuntimeError(f"Unsupported lab jack model {self.model!r}; refusing control")
            self.steps_per_mm = STEPS_PER_MM[self.model]
        except BaseException:
            self.close()
            raise

    def _write(self, message, channel=1, parameter=0, data=None):
        if data is None:
            payload = struct.pack("<HBBBB", message, channel, parameter, 0x50, 1)
        else:
            payload = struct.pack("<HHBB", message, len(data), 0xD0, 1) + data
        if self.debug:
            print(f"APT TX: {payload.hex(' ')}", file=sys.stderr)
        if self.serial.write(payload) != len(payload):
            raise RuntimeError("Incomplete APT write; controller state is uncertain")

    def _read_exact(self, size, deadline):
        data = bytearray()
        while len(data) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("No APT response before timeout; check USB communication and RTS/CTS state")
            self.serial.timeout = min(self.timeout, remaining)
            chunk = self.serial.read(size - len(data))
            if not chunk:
                continue
            data.extend(chunk)
        return bytes(data)

    def _receive(self, wanted, timeout=None):
        deadline = time.monotonic() + (self.timeout if timeout is None else positive_timeout(timeout))
        while True:
            header = self._read_exact(6, deadline)
            message, size, destination, source = struct.unpack("<HHBB", header)
            if destination & 0x7F != 1 or source != 0x50:
                raise RuntimeError(f"Unexpected APT routing: {header.hex()}")
            data = b""
            if destination & 0x80:
                if size > 1024:
                    raise RuntimeError("Oversized APT packet")
                data = self._read_exact(size, deadline)
            if self.debug:
                print(f"APT RX: {(header + data).hex(' ')}", file=sys.stderr)
            if message in (0x0080, 0x0081):
                detail = "generic controller fault notification; specific cause unavailable"
                if message == 0x0081 and len(data) == 68:
                    request, code = struct.unpack_from("<HH", data)
                    notes = data[4:].split(b"\x00", 1)[0].decode("ascii", errors="replace")
                    detail = f"request=0x{request:04x}, code=0x{code:04x}, notes={notes!r}"
                raise RuntimeError(f"Lab jack returned APT fault 0x{message:04x} "
                                   f"while waiting for 0x{wanted:04x}: {detail}; "
                                   f"raw={(header + data).hex(' ')}")
            if message == wanted:
                if message == 0x0444 and (destination & 0x80 or header[2:4] != b"\x01\x00"):
                    raise RuntimeError("Invalid APT home completion channel or format")
                if message == 0x0464 and (len(data) != 14 or struct.unpack_from("<H", data)[0] != 1):
                    raise RuntimeError("Invalid APT move completion channel or format")
                return data
            if message not in EVENTS:
                raise RuntimeError(f"Unexpected APT message 0x{message:04x}")

    def _query(self, request, reply, channel=1, timeout=None):
        self._write(request, channel=channel)
        return self._receive(reply, timeout=timeout)

    def _channel_reply(self, request, reply, length, timeout=None):
        data = self._query(request, reply, timeout=timeout)
        if len(data) != length or struct.unpack_from("<H", data)[0] != 1:
            raise RuntimeError(f"Invalid channel reply 0x{reply:04x}: {data.hex()}")
        return data

    def get_position(self):
        data = self._channel_reply(0x0411, 0x0412, 6)
        return struct.unpack_from("<i", data, 2)[0] / self.steps_per_mm

    def get_status(self, timeout=None):
        data = self._channel_reply(0x0429, 0x042A, 6, timeout=timeout)
        return struct.unpack_from("<I", data, 2)[0]

    def inspect(self):
        status = self.get_status()
        return {"port": self.port, "model": self.model, "serial": self.serial_number,
                "position_mm": self.get_position(), "status": f"0x{status:08x}",
                "homed": bool(status & HOMED), "moving": bool(status & MOVING),
                "enabled": bool(status & ENABLED), "fault": bool(status & FAULTS)}

    def _ready(self, homed=True):
        status = self.get_status()
        if status & FAULTS or status & MOVING or not status & ENABLED:
            raise RuntimeError(f"Lab jack must be enabled, stationary and fault-free (0x{status:08x})")
        if homed and not status & HOMED:
            raise RuntimeError("Lab jack is not homed; run labjack_controller.py --home first")

    def require_homed(self):
        """Check live homed/enabled/stationary/fault-free state, never a file."""
        self._ready()

    def _initialize_motion(self):
        # APT requires home parameters to enable home/move completion messages.
        # Resend the exact current bytes, preserving velocity and offset settings.
        data = self._channel_reply(0x0441, 0x0442, 14)
        self._write(0x0440, data=data)

    def _motion(self, command, completion, timeout, data=None, target=None):
        timeout = positive_timeout(timeout)
        self._initialize_motion()
        try:
            self._write(command, data=data)
            self._receive(completion, timeout=timeout)
            self._ready()
            actual = self.get_position()
            if target is not None and abs(actual - target) > 0.01:
                raise RuntimeError(f"Lab jack position mismatch: requested {target}, read {actual} mm")
            return actual
        except BaseException:
            try:
                self._write(0x0465, parameter=2)
            except Exception as error:
                print(f"Could not send lab jack stop: {error}", file=sys.stderr)
            raise

    def home(self, timeout=120):
        timeout = positive_timeout(timeout)
        self._ready(homed=False)
        record_home(self.serial_number, self.model, None)
        position = self._motion(0x0443, 0x0444, timeout)
        record_home(self.serial_number, self.model, home_timestamp())
        return position

    def move_to(self, target_mm, timeout=120):
        target = position_mm(target_mm)
        timeout = positive_timeout(timeout)
        self._ready()
        actual = self.get_position()
        if abs(actual - target) <= 1 / self.steps_per_mm:
            return actual
        data = struct.pack("<Hi", 1, round(target * self.steps_per_mm))
        return self._motion(0x0453, 0x0464, timeout, data=data, target=target)

    def stop(self, timeout=120):
        timeout = positive_timeout(timeout)
        self._write(0x0465, parameter=2)
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Lab jack did not stop before timeout")
            if not self.get_status(timeout=min(self.timeout, remaining)) & MOVING:
                return
            time.sleep(min(0.1, max(0, deadline - time.monotonic())))

    def close(self):
        self.serial.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


def diagnose(port):
    """Use an independent APT implementation for three read-only queries.

    No model assumptions, motion, motor settings, or fault clearing are used.
    A failed query does not prevent gathering the other diagnostic replies.
    """
    from pylablib.devices import Thorlabs

    failed = False
    device = Thorlabs.BasicKinesisDevice(resolve_port(port))
    try:
        # BasicKinesisDevice's serial startup deasserts RTS. The user's
        # MLJ150/M stopped replying in that state, so restore it explicitly.
        transport = device.instr.instr
        transport.rts = True
        time.sleep(0.05)
        print(f"pylablib serial: RTS={transport.rts}, CTS={transport.cts}", flush=True)
        for label, request, reply, channel in (("identity", 0x0005, 0x0006, 0),
                                                ("status", 0x0429, 0x042A, 1),
                                                ("position", 0x0411, 0x0412, 1)):
            print(f"{label}: requesting 0x{request:04x} with pylablib", flush=True)
            try:
                device.send_comm(request, param1=channel)
                response = device.recv_comm()
                print(f"{label}: {response}", flush=True)
                if response.messageID != reply:
                    failed = True
                    print(f"{label}: expected 0x{reply:04x}, received 0x{response.messageID:04x}")
            except Exception as error:
                failed = True
                print(f"{label}: {error}", flush=True)
    finally:
        device.close()
    return int(failed)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Thorlabs APT lab jack control (MLJ050/MLJ150/MLJ150/M)")
    parser.add_argument("--port", default=os.environ.get("LABJACK_PORT", "auto"),
                        help="Serial port; default LABJACK_PORT or automatic lab jack detection")
    parser.add_argument("--timeout", type=positive_timeout, default=120,
                        help="Home/move/stop completion timeout in seconds (default 120)")
    parser.add_argument("--debug", action="store_true", help="Print transmitted and received APT packets")
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--list-ports", action="store_true", help="List serial metadata without opening hardware")
    actions.add_argument("--inspect", action="store_true", help="Read identity, position and status without moving")
    actions.add_argument("--diagnose", action="store_true", help="Try identity/status/position queries with pylablib; no motion")
    actions.add_argument("--home", action="store_true", help="Home the lab jack")
    actions.add_argument("--move", type=position_mm, metavar="MM", help="Absolute nominal travel from home in 0..50 mm")
    actions.add_argument("--stop", action="store_true", help="Stop lab jack motion with deceleration")
    args = parser.parse_args(argv)
    try:
        if args.diagnose:
            return diagnose(args.port)
        if args.list_ports:
            from serial.tools import list_ports
            for port in list_ports.comports():
                print(f"{port.device}: {port.description}; serial={port.serial_number}; {port.hwid}")
            return
        with LabJack(args.port, debug=args.debug) as jack:
            print(f"Connected: {jack.model}, serial {jack.serial_number}, port {jack.port}")
            if args.home:
                print(f"Homed: {jack.home(args.timeout):.6f} mm")
            elif args.move is not None:
                print(f"Move complete: {jack.move_to(args.move, args.timeout):.6f} mm")
            elif args.stop:
                jack.stop(args.timeout)
                print("Stopped")
            else:
                for key, value in jack.inspect().items():
                    print(f"{key}: {value}")
    except (Exception, KeyboardInterrupt) as error:
        print(f"Lab jack: {error or 'interrupted'}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
