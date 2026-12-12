"""Compatibility import for :mod:`backend.accounts.credentials`."""

import sys

from backend.accounts import credentials as _implementation

sys.modules[__name__] = _implementation
