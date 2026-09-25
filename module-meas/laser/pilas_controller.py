#!/usr/bin/env python3
"""PILAS controller: inspect TUNE, set TUNE, or select auto/manual mode.

Confirm compatibility with the manual supplied with YOUR controller before use.
See pilas_tune.md for protocol sources, prerequisites, and examples.
"""

import argparse
from decimal import Decimal, InvalidOperation
import os
import re
import sys
import time


# AEe: setting/readback tested; AEb: identity and readback tested only.
KNOWN_FIRMWARE = ("SW.PiLas.V1.1.AEe", "SW.PiLas.V1.1.AEb")


def percent(text):
    """Reject rounding, nonfinite values, and values outside the protocol range."""
    try:
        value = Decimal(text)
        if not value.is_finite() or not 0 <= value <= 100:
            raise ValueError
        if value * 10 != (value * 10).to_integral_value():
            raise ValueError
        return value
    except (InvalidOperation, ValueError):
        raise argparse.ArgumentTypeError("Use 0..100 percent in steps of 0.1") from None


def exchange(port, command):
    """One request, one bounded CRLF reply; unexpected formats fail closed."""
    if port.in_waiting:
        raise RuntimeError("Unsolicited/pending serial input; refusing next command")
    payload = (command + "\r").encode("ascii")
    print(f"TX: {command}", flush=True)
    if port.write(payload) != len(payload):
        raise RuntimeError("Incomplete write; controller state is uncertain")
    reply = port.read_until(b"\n", size=512)
    if not reply.endswith(b"\r\n"):
        raise RuntimeError(f"Missing or incomplete CRLF response: {reply!r}")
    text = reply[:-2].decode("ascii")
    print(f"RX: {text}", flush=True)
    return text


def state(port):
    # Section 6 specifies 15 integer fields. Field 14 uses 0.01%, whereas
    # tune= uses 0.1%. Do not assume these two scales are interchangeable.
    response = exchange(port, "mState?")
    if not re.fullmatch(r"-?\d+(?: +-?\d+){14}", response):
        raise RuntimeError("Unrecognized mState reply; check firmware/manual offline")
    values = tuple(map(int, response.split()))
    if values[5] not in (0, 1):
        raise RuntimeError("Invalid TUNE mode readback")
    if not 0 <= values[13] <= 10000:
        raise RuntimeError("Invalid TUNE readback")
    return values


def set_mode(port, mode):
    """Select a TUNE mode and verify it before returning the new state."""
    wanted = {"manual": 0, "auto": 1}[mode]
    before = state(port)
    if before[5] == wanted:
        print(f"TUNE mode already {mode}")
        return before
    if exchange(port, f"tm={wanted}") != "done":
        raise RuntimeError("Mode change not acknowledged; controller state is uncertain")
    after = state(port)
    if after[5] != wanted:
        raise RuntimeError("TUNE mode readback mismatch")
    check_settings(before, after)
    print(f"Verified TUNE mode: {mode}")
    return after


def check_settings(before, after):
    # TUNE and its mode may change intentionally; measured values may fluctuate.
    if any(before[i] != after[i] for i in (1, 2, 3, 4, 6, 12, 14)):
        raise RuntimeError("Other controller settings changed during the operation")


def apply_tune(port, target):
    target = percent(str(target))
    before = set_mode(port, "manual")
    if target == Decimal(before[13]) / 100:
        print("Already at requested TUNE; no TUNE write sent")
        return
    # Never retry a write: a missing reply does not mean it was not applied.
    if exchange(port, f"tune={int(target * 10):04d}") != "done":
        raise RuntimeError("TUNE not acknowledged; controller state is uncertain")
    after = state(port)
    if after[13] != int(target * 100) or after[5] != 0:
        raise RuntimeError("TUNE value/mode readback mismatch; controller state is uncertain")
    check_settings(before, after)
    print(f"Verified TUNE: {target:.1f}% (manual)")


def read_identity(port):
    """Read a bounded version reply without assuming a model or firmware."""
    if port.in_waiting:
        raise RuntimeError("Pending serial input; refusing identity query")
    print("TX: version?", flush=True)
    if port.write(b"version?\r") != 9:
        raise RuntimeError("Incomplete identity query")
    # version? is multiline; this controller prefixes its reply with two NULs.
    response = bytearray()
    old_timeout = port.timeout
    port.timeout = 0.1
    deadline = time.monotonic() + 3
    try:
        while time.monotonic() < deadline and len(response) < 4096:
            response.extend(port.read(min(port.in_waiting or 1, 4096 - len(response))))
    finally:
        port.timeout = old_timeout
    identity = bytes(response).lstrip(b"\x00").decode("ascii")
    if len(response) >= 4096 or not identity.strip() or not identity.endswith("\r\n"):
        raise RuntimeError(f"Missing, incomplete or oversized identity reply: {bytes(response)!r}")
    print("RX:", flush=True)
    fields = [line.partition(":") for line in identity.splitlines()]
    width = max((len(label) for label, separator, _ in fields if separator), default=0)
    for label, separator, value in fields:
        if separator:
            print(f"  {label + ':':<{width + 1}} {value.strip()}", flush=True)
        else:
            print(f"  {label}", flush=True)
    return identity


def verify_protocol(identity):
    if not any(f"software version: {version}\r\n" in identity for version in KNOWN_FIRMWARE):
        raise RuntimeError("Unrecognized firmware; no further commands sent")


def inspect_tune(port):
    """Read TUNE after the caller has verified the protocol."""
    values = state(port)
    mode = "manual" if values[5] == 0 else "automatic"
    print(f"TUNE: {Decimal(values[13]) / 100:.2f}% ({mode})")
    print("Inspection complete; no setting commands sent")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--tune", type=percent, help="Target percent")
    action.add_argument("--inspect", action="store_true", help="Read identity and TUNE only")
    action.add_argument("--identity", action="store_true", help="Read version? only, including unknown firmware")
    action.add_argument("--list-ports", action="store_true", help="List serial metadata without opening ports")
    action.add_argument("--mode", choices=("auto", "manual"), help="Set TUNE mode")
    parser.add_argument("--port", default=os.environ.get("PILAS_PORT"),
                        help="Laser serial device (or PILAS_PORT); e.g. /dev/ttyUSB1, COM3")
    parser.add_argument("--baudrate", type=int, default=19200,
                        help="Serial baud rate from controller manual (default: 19200)")
    args = parser.parse_args(argv)
    if args.baudrate <= 0:
        parser.error("--baudrate must be positive")
    if args.list_ports:
        from serial.tools import list_ports

        ports = sorted(list_ports.comports(), key=lambda item: item.device)
        for item in ports:
            print(f"{item.device}: {item.description}\n  {item.hwid}")
        if not ports:
            print("No serial ports found")
        return 0
    if not args.port:
        parser.error("Hardware access requires --port or PILAS_PORT; use --list-ports")
    import serial

    # Configure before opening. Drivers may still briefly toggle control lines;
    # first commissioning must be done with the sensitive optical path isolated.
    port = serial.Serial(port=None, baudrate=args.baudrate, bytesize=serial.EIGHTBITS,
                         parity=serial.PARITY_NONE, stopbits=serial.STOPBITS_ONE,
                         timeout=2, write_timeout=2, xonxoff=False,
                         rtscts=False, dsrdtr=False,
                         **({"exclusive": True} if os.name == "posix" else {}))
    port.dtr = False
    port.rts = False
    port.port = args.port
    try:
        port.open()
        identity = read_identity(port)
        if args.identity:
            print("Identity inspection complete; no setting commands sent")
            return 0
        verify_protocol(identity)
        if args.inspect:
            inspect_tune(port)
        elif args.mode:
            set_mode(port, args.mode)
        else:
            apply_tune(port, args.tune)
    except (OSError, RuntimeError, UnicodeError, serial.SerialException) as exc:
        print(f"Stopped: {exc}. No retry or rollback attempted; inspect controller "
              "before any further operation.", file=sys.stderr)
        return 1
    finally:
        port.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
