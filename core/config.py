"""Compatibility import for :mod:`backend.runtime.config`."""

import sys

from backend.runtime import config as _implementation

sys.modules[__name__] = _implementation
