"""Compatibility import for :mod:`backend.review.mcp_lifecycle`."""

import sys

from backend.review import mcp_lifecycle as _implementation

sys.modules[__name__] = _implementation
