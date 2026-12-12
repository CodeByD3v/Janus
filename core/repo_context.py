"""Compatibility import for :mod:`backend.knowledge.repo_context`."""

import sys

from backend.knowledge import repo_context as _implementation

sys.modules[__name__] = _implementation
