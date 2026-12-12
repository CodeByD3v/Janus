"""Compatibility import for :mod:`backend.github.publication`."""

import sys

from backend.github import publication as _implementation

sys.modules[__name__] = _implementation
