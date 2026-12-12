"""Compatibility import for :mod:`backend.runtime.observability`."""

import sys

from backend.runtime import observability as _implementation

sys.modules[__name__] = _implementation
