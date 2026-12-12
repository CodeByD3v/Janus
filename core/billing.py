"""Compatibility import for :mod:`backend.accounts.billing`."""

import sys

from backend.accounts import billing as _implementation

sys.modules[__name__] = _implementation
