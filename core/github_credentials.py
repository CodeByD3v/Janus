"""Compatibility import for :mod:`backend.github.credentials`."""

import sys

from backend.github import credentials as _implementation

sys.modules[__name__] = _implementation
