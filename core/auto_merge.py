"""Compatibility import for :mod:`backend.github.auto_merge`."""

import sys

from backend.github import auto_merge as _implementation

sys.modules[__name__] = _implementation
