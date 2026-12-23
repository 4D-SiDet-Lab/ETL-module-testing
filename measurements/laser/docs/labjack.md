# Thorlabs lab jack

`labjack_controller.py` connects directly to a Thorlabs APT motorized lab jack,
independently of the PILAS laser, stepper stage, and DAQ. It supports MLJ050 and
MLJ150 controllers (including MLJ150/M), with model verification before control. Importing the module
opens no hardware. Install `pyserial` or use the existing `.venv`.

```bash
.venv/bin/python labjack_controller.py --list-ports
.venv/bin/python labjack_controller.py --inspect
.venv/bin/python labjack_controller.py --home
.venv/bin/python labjack_controller.py --move 10
.venv/bin/python labjack_controller.py --stop
```

Each invocation performs one action and closes the serial port. `--inspect`
reads identity, position and status; it sends no motor-setting or motion commands.
`--home` moves to the home reference. `--move MM` requests absolute nominal travel
from home, within 0–50 mm, and requires the lab jack to be homed, enabled,
stationary and fault-free. No automatic homing is performed. Position readback
must agree within 0.01 mm. `--stop` requests a decelerated stop.
Home/move failures and interruption request a stop; setting and movement commands
are never retried. Existing velocity and home settings are preserved.
Home and move completion packets must have the expected channel and format.
Position mismatches also request a stop, and current-limit faults block motion.

Automatic detection uses both USB ID and lab jack description/serial prefix,
so the stepper stage is excluded despite sharing USB VID/PID `0403:faf0`.
An absent or ambiguous device requires `--port` to select a device explicitly.
`LABJACK_PORT` sets the default; `--port` overrides it. Stable Linux by-id paths
are accepted directly:

```bash
export LABJACK_PORT=/dev/serial/by-id/usb-Thorlabs_APT_Labjack_49123844-if00-port0
.venv/bin/python labjack_controller.py --inspect
```

`--timeout 120` sets the home/move/stop completion wait. Each serial read/write is
also bounded. A controller fault stops the operation with a diagnostic; the
software does not reset or clear faults automatically.

## Protocol and units

The implementation uses APT binary messages at 115200 baud, 8N1, with RTS/CTS
hardware flow control and a 50 ms settling delay before and after purging the
serial buffers when opening the connection. Hardware identity (`0x0005`), position
(`0x0411`) and status (`0x0429`) queries verify responses and channel IDs.
Fault messages (`0x0080`/`0x0081`) fail the operation immediately.
RTS stays asserted after purging. A trial using pylablib's RTS-deassertion
sequence suppressed all responses on the attached MLJ150/M, so it was removed.

Before a home or move, the current home parameters are read and resent byte for
byte. This enables home/move completion messages as required by the
[Thorlabs APT protocol, lab jack initialization section](https://www.thorlabs.com/Software/Motion%20Control/APT_Communications_Protocol.pdf).
The software waits for the corresponding completion message and verifies status.

The nominal position conversions are 409600 microsteps/mm for MLJ050, documented
in the [manufacturer's APT conversion table](https://www.thorlabs.com/software/apt/APT_Communications_Protocol_Rev_15.pdf),
and 1228800 microsteps/mm for MLJ150, documented in the
[manufacturer's MLJ150 specifications](https://www.thorlabs.com/catalogpages/Obsolete/2023/MLJ150_M.pdf).
The same specifications cover MLJ150/M: `/M` changes the mounting taps to M6,
while travel and nominal position conversion are shared. Both `MLJ150` and
`MLJ150/M` identity strings are accepted. Identity queries do not depend on
the model or position conversion, which are selected only after a valid reply.
These positions describe travel from the home reference, not platform height
above the table. Device-specific factory calibration files are not applied.
The 50 mm range is the nominal device travel, not a measured clearance envelope
for equipment mounted on the lab jack.

## Previously recorded attached hardware inspection, 2026-10-01

USB discovery found the APT lab jack, serial `49123844`, on `/dev/ttyUSB1`, and
the stepper controller, serial `70117664`, on `/dev/ttyUSB0`. The PILAS adapter
was absent. Device names may change; automatic discovery avoids hard-coded ports.
The lab jack returned `80 00 00 00 01 50` (APT fault response) to hardware identity
queries, so its model, position and homing state could not yet be read. Check its
controller fault indicators, then rerun `--inspect`. This generic response does
not identify the specific fault or establish a power-supply failure. No motion or
motor-setting commands were sent during this inspection. Control writes have
only been tested with simulated APT responses.

## Current software verification, 2026-10-01

The sandbox exposes no USB serial ports, but execution outside the sandbox can
access the attached jack on the lab computer. The 23 offline tests pass, covering the supported model
conversions, discovery, home/move/stop, malformed completion packets, controller
faults, position mismatches, timeouts, and preservation of home settings.
Read-only communication has now been verified after the user power-cycled the
controller. Homing and commanded motion have not yet been verified on hardware.

The connection now enables RTS/CTS flow control as specified in the APT USB
initialization procedure; the earlier implementation disabled it. The user
confirmed that this change alone still produced `80 00 00 00 01 50` during the
identity query. A subsequent trial deasserting RTS caused identity, status and
position queries to time out in both our driver and pylablib. The user confirmed
the unit is an MLJ150/M, is powered, and operates manually. RTS is now kept
asserted in our driver and explicitly restored in the pylablib diagnostic path.

### Direct hardware investigation

Execution outside the sandbox confirmed USB serial `49123844` on `/dev/ttyUSB1`
and `/dev/serial/by-id/usb-Thorlabs_APT_Labjack_49123844-if00-port0`.
No other process held the serial port; baud was 115200, 8N1, and RTS and CTS
were asserted. Our driver and pylablib both received `80 00 00 00 01 50`.

The following communication checks produced the same fault notification:

- Identity, status, position, channel-enable-state and home-parameter read queries.
- RTS/CTS enabled and disabled, with DTR asserted and deasserted.
- Identity queries to the standalone (`0x50`), rack (`0x11`) and bay (`0x21`) addresses.
- The older APT `0x0018` address-initialization message, followed by read queries.

No homing, motion, motor-parameter changes or fault clearing were sent during
these checks. Replies fail before model selection or millimeter conversion.
The user confirmed manual control works on the powered MLJ150/M.

A reset of just the FTDI UART transport was attempted but could not be issued:
raw USB access requires root, and noninteractive sudo requires a password.
The user subsequently power-cycled the controller and confirmed manual movement.

### Recovery and current findings

After that power cycle, both `--inspect --debug` and `--diagnose` succeeded.
The unchanged driver read the following hardware identity and state:

- Model reported over APT: `MLJ150`; the physical product is MLJ150/M.
- Serial: `49123844`; firmware bytes decode as version `3.0.5`.
- Status: `0x80001001`: enabled, stationary, unhomed; no fault bits set.
- Raw position: `-18130` steps, nominally `-0.014754231770833333` mm.
  Because the jack is unhomed, this is not an established absolute height.

Five successive connections and 100 additional status/position read queries
passed. Current home, velocity, limit-switch and general-move parameter reads
also succeeded. No motor settings, homing or movement commands were sent.
Successful identity, status, position and home-parameter payloads are retained in
`tests/fixtures/labjack_mlj150_readback.json` for a regression test.

The attached device uses Linux `ftdi_sio` on kernel
`5.14.0-570.51.1.el9_6.x86_64`. Both Python implementations use that same serial
driver, so their agreement alone does not exclude a shared driver problem.
However, repeated success with unchanged software after the device power cycle
does not support a persistent incompatible or broken host driver.
The USB device address changed from 19 to 23, meaning the power cycle also reset
and re-enumerated the USB interface. This test cannot distinguish controller
firmware state from FTDI/USB-link state, or determine the original trigger.

The [pylablib Thorlabs documentation](https://pylablib.readthedocs.io/en/stable/devices/Thorlabs_kinesis.html#standard-motors)
describes controllers entering a state where they no longer communicate,
particularly after an incorrect generic-USB versus rack communication mode,
and recommends power cycling. This is a related precedent, not proof that the
same trigger caused this MLJ150 fault. No verified public report of the exact
MLJ150/M packet sequence was found in the searches performed.
The [Thorlabs APT protocol](https://www.thorlabs.com/software/apt/APT_Communications_Protocol_Rev_15.pdf)
documents `0x0080` as a generic fault notification and gives a BBD103 overcurrent
example. The short packet does not establish that this jack had an overcurrent
condition; its specific cause remains unknown.

For packet tracing without motion, use:

```bash
python3 labjack_controller.py --port /dev/ttyUSB1 --inspect --debug
```

`0x0080` is a generic controller fault notification. Its zero parameter bytes
do not provide a specific cause. Errors now include the expected reply and the
full received packet. For `0x0081`, the reported request ID, code and text are
decoded. Fault notifications still fail the operation rather than being ignored.

For an independent read-only comparison using pylablib (also used by the stepper
stage), run:

```bash
python3 labjack_controller.py --port /dev/ttyUSB1 --diagnose
```

This mode restores RTS after pylablib's startup sequence, prints RTS and CTS,
then sends only identity, status and position requests and prints raw replies.
It attempts all three even if identity fails, closes the port, and exits with
status 1 if any request fails or receives an unexpected reply. It requires
`pylablib`. Position data is in raw device units; no model or millimeter
conversion is assumed. Diagnostic replies never authorize motion.

Offline tests:

```bash
.venv/bin/python -m unittest discover -s tests -p 'test_labjack_controller.py' -v
```
