"""Compatibility import for :mod:`backend.notifications.webhook_transport`."""

import sys

from backend.notifications import webhook_transport as _implementation

sys.modules[__name__] = _implementation
