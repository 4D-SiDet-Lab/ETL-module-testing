"""One entry point for the existing acquisition/scan code and QC workflow."""

import sys
from .cli import main

KINDS = {"acquire": "acquisition", "position": "position scan", "tune": "tune scan", "qc": "qc"}
if len(sys.argv) < 2 or sys.argv[1] not in KINDS:
    raise SystemExit("Usage: python -m laser_daq {acquire,position,tune,qc} [options]")
raise SystemExit(main(KINDS[sys.argv[1]], sys.argv[2:]))
