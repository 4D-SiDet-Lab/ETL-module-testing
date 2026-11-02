# PILAS controller

`pilas_controller.py` provides direct commands to inspect TUNE, set TUNE, and
select auto/manual mode. Commands execute immediately; there is no `--apply`
step or expected/minimum/maximum TUNE argument. Importing the module opens no
hardware.

## Laser emission is manual only

**Software must never switch the laser on (or off).** Laser emission with the
enclosure open is dangerous, so turning the laser on is always a deliberate
physical action by a person at the controller: the key switch, then the
front-panel ON button. The key is the primary physical control; the ON button is
the backup that keeps emission off if the key is left on.

The PILAS manual (section 3.3 and the RS232 command list) documents remote
emission commands: `ld=1`/`ld=0` (pulsed) and `cw=1`/`cw=0` (CW). They are
deliberately not supported. `exchange()` in `pilas_controller.py` refuses any
`ld=` or `cw=` command with `PermissionError` before writing to the port, and a
regression test (`test_software_never_switches_emission`) enforces this.
Do not add a bypass, a "laser on" option to a scan, or a direct serial write of
these commands. Decided with the operator on 2026-10-28.

Software may only *read* the emission state and refuse to take data when it is
off (see "Emission button" below).

## Usage

Activate the environment containing `pyserial`, then select your laser port:

```bash
source .venv/bin/activate
python pilas_controller.py --list-ports
export PILAS_PORT=/dev/serial/by-id/YOUR_LASER_ID
```

Run one action per invocation:

```bash
python pilas_controller.py --inspect
python pilas_controller.py --tune 86.1
python pilas_controller.py --mode auto
python pilas_controller.py --mode manual
```

`--tune` accepts 0–100 percent in steps of 0.1. It switches to manual mode if
necessary, verifies that switch, then sets and verifies TUNE. It leaves the
controller in manual mode, even if the requested TUNE already matched the
initial value. `--inspect` prints the current TUNE and mode without changing
settings. `--mode` changes only the TUNE mode and verifies it; selecting the
current mode sends no setting command.

`--port YOUR_PORT` overrides `PILAS_PORT`. Linux `/dev/ttyUSB*` and
`/dev/serial/by-id/...`, macOS `/dev/cu.*`, and Windows `COM*` names are accepted.
On Windows PowerShell, use `$env:PILAS_PORT = 'COM3'`. No port is hard coded or
automatically selected. `--list-ports` reads metadata without opening devices.
`--baudrate` defaults to 19200, with 8N1 and no flow control.

`--identity` reads only `version?`, including for unfamiliar firmware. Other
actions check for the observed AEb or AEe firmware before accessing state or
settings. Unexpected replies stop the operation. Writes are never retried or
rolled back: if a TUNE write fails after switching mode, manual mode may remain
active. Emission, trigger, frequency, and saved settings are not commanded.

## Acquisition requires a connected laser

`python -m laser_daq` (acquire, position, tune, and QC), its wrapper scripts,
and `dy_laser_self_trigger_standalone_v12.py` check the PILAS port before
configuring hardware or moving the stage. If the port is absent, acquisition
exits with status 1 and reports:

```text
Error: The laser is turned off. Please turn it on before trying to take data.
```

Acquisition defaults to `PILAS_PORT` when set, otherwise discovers the observed
PILAS adapters by serial number (`A505ZP7D` or `BG01VUC3`) or a PILAS device
description. Use `--pilas-port` for another adapter. A Thorlabs APT port is
rejected as a laser port. The shared hardware session verifies the PILAS
protocol before DAQ configuration and rechecks port presence before each point
and before enabling acquisition triggers. `--dry-run` remains available with
the laser disconnected.

## Protocol and verification

Protocol reference: [manufacturer's PILAS sample manual](https://contentnktphotonics.s3.eu-central-1.amazonaws.com/PILAS/PILAS%20Manual%20Sample%20EU.pdf),
sections 3.3, 3.4.4, and 6. Commands end with CR and replies with CRLF.
`tune=0861` requests 86.1%; `tm=0` selects manual and `tm=1` selects automatic.
Setting commands acknowledge with `done`. The 15-field `mState?` reply reports
mode in field 6 and TUNE in hundredths of a percent in field 14.

**Emission button.** Field 2 of `mState?` follows the front-panel emission
button: 1 = on, 0 = off. This was verified on the AEb controller on 2026-10-28
by toggling the button while polling; only field 2 changed. With the button off
(key on), the controller still answers and its 40 kHz trigger keeps running
(field 12 read 40009), but no light reaches the sensor and acquisitions record
no signal. Data taking therefore requires field 2 = 1:

- `laser_daq` checks it when the session opens, at every point, before every
  trigger start, and after every `locate` count probe.
- `dy_laser_self_trigger_standalone_v12.py` checks it at startup, at the start of
  each acquisition, and before each hitmap-scan pixel.
- `python pilas_controller.py --check-emission` exits 1 unless it is on
  (read-only; it sends only `version?` and `mState?`).

TUNE controls pulse amplitude/width. **Lower TUNE increases pulse amplitude.**
The script validates the protocol range, not experiment-specific optical limits.

The older controller identified by the operator as Advanced Laser Diode Systems
“EIG20000DX” returned the following on 2026-09-14:

- Controller `PLC1060CW0F00000864`, hardware `PiLas_Control_PCB_Rev.2.1`.
- Head `PLH1060CW0F00000864`, 1060 nm.
- Firmware `SW.PiLas.V1.1.AEb`.
- Adapter serial `A505ZP7D`, `/dev/ttyUSB1` at inspection time.
- `mState?`: `0 1 0 1 1 0 0 1 1 100 2231 495 100 8610 0`.
- `tune?`: `86.10 %`; `tm?`: `manual`.

AEb identity and readback were verified on hardware; setting commands have not
been tested on that controller, and its manual was unavailable. AEe setting
and mode commands were tested previously, as recorded below. The simplified
CLI and automatic mode transition were tested with simulated serial replies;
no hardware settings were changed during this code update.

Run the offline regression tests with:

```bash
python -m unittest discover -s tests -p 'test_pilas_tune.py' -v
```

## Historical AEe USB connection and test (2026-09-10)

The IDs and state below describe the previous controller, not setup defaults
or the state of the currently connected AEb controller.

- Port: `/dev/serial/by-id/usb-FTDI_FT232R_USB_UART_BG01VUC3-if00-port0`
  (resolved to `/dev/ttyUSB1` at test time).
- Controller: `PLC1060CW0F00001295`, hardware `PiLas_Control_PCB_Rev.2.5`.
- Head: `PLH1060CW0F00001295`, 1060 nm.
- Firmware: `SW.PiLas.V1.1.AEe`.

Read identity and current TUNE without changing settings:

```bash
python pilas_controller.py --inspect \
  --port /dev/serial/by-id/usb-FTDI_FT232R_USB_UART_BG01VUC3-if00-port0
```

This queries `version?` and `mState?`. The identity reply is multiline and
occasionally starts with two NUL bytes; inspection handles that observed prefix.
Direct queries also returned `tune mode:\t\tauto` and
`tune value:\t\t     50.00 %`. The script uses the verified numeric `mState?`
format for its checks rather than parsing those human-readable labels.

The initial state was 50.00%, automatic TUNE. The only setting commands sent
during the approved test, in order, were:

```text
tm=0        -> done    manual TUNE; readback remained 50.00%
tune=0501   -> done    readback 50.10%
tune=0500   -> done    readback 50.00%
tm=1        -> done    automatic TUNE restored; readback 50.00%
```

Each command ended with CR. The test checked state between changes and
confirmed the original control settings were restored. No emission, trigger,
frequency, or persistent-storage commands were sent. Interlock state stayed 0;
pulsed-emission state stayed 1; trigger source stayed internal at 40 MHz.
These are controller register reports, not measurements of optical output.
Temperature varied slightly during the test.
