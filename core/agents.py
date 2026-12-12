"""Compatibility import for :mod:`backend.review.agents`."""

import sys

from backend.review import agents as _implementation

sys.modules[__name__] = _implementation
