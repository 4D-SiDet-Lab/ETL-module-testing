# Agent instructions

## Lab safety rules

- **Never switch the PILAS laser on (or off) from software.** Turning the laser on
  is a physical action by a person at the controller (key switch, then the
  front-panel ON button), because emission with the enclosure open is dangerous.
  Do not send `ld=` or `cw=`, add a "laser on" option, or bypass the refusal in
  `pilas_controller.exchange()`. If emission is off, stop and ask the operator to
  turn it on. Details: `docs/pilas_tune.md` ("Laser emission is manual only").
