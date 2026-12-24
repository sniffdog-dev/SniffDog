"""Sniffdog Python package."""

import os as _os
import sys as _sys

__version__ = "0.5.0"

# Agents and hooks start Sniffdog in somebody's project, with that project's PYTHONPATH. A package of its own called `backend` would
# be taken for the one that belongs here, and nothing would start: what is installed next to this file goes first.
_HERE = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _sys.path[:1] != [_HERE]:
    _sys.path.insert(0, _HERE)
