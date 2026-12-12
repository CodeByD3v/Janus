"""Compatibility import for :mod:`backend.runtime.diagnostics`."""

import sys

from backend.runtime import diagnostics as _implementation

sys.modules[__name__] = _implementation
