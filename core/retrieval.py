"""Compatibility import for :mod:`backend.knowledge.retrieval`."""

import sys

from backend.knowledge import retrieval as _implementation

sys.modules[__name__] = _implementation
