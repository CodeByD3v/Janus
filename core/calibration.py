"""Compatibility import for :mod:`backend.runtime.calibration`."""

import sys

from backend.runtime import calibration as _implementation

sys.modules[__name__] = _implementation
