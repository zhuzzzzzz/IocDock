#!/usr/bin/env python3

import os, sys

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from core.cli_framework import dispatch
from core.commands import COMMANDS

if __name__ == "__main__":
    sys.exit(dispatch(COMMANDS, sys.argv[1:]))