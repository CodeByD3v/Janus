"""Compatibility import for :mod:`backend.sandbox.path_safety`."""

import sys

from backend.sandbox import path_safety as _implementation

sys.modules[__name__] = _implementation
