"""Compatibility import for :mod:`backend.github.materializer`."""

import sys

from backend.github import materializer as _implementation

sys.modules[__name__] = _implementation
