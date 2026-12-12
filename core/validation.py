"""Compatibility import for :mod:`backend.sandbox.validation`."""

import sys

from backend.sandbox import validation as _implementation

sys.modules[__name__] = _implementation
