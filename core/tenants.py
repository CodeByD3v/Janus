"""Compatibility import for :mod:`backend.accounts.tenants`."""

import sys

from backend.accounts import tenants as _implementation

sys.modules[__name__] = _implementation
