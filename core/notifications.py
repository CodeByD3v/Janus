"""Compatibility import for :mod:`backend.notifications.service`."""

import sys

from backend.notifications import service as _implementation

sys.modules[__name__] = _implementation
