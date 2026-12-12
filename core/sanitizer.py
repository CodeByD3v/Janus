"""Compatibility import for :mod:`backend.runtime.sanitizer`."""

import sys

from backend.runtime import sanitizer as _implementation

sys.modules[__name__] = _implementation
