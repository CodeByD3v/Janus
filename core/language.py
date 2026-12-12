"""Compatibility import for :mod:`backend.review.language`."""

import sys

from backend.review import language as _implementation

sys.modules[__name__] = _implementation
