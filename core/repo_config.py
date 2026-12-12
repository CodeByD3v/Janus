"""Compatibility import for :mod:`backend.review.repo_config`."""

import sys

from backend.review import repo_config as _implementation

sys.modules[__name__] = _implementation
