"""Compatibility import for :mod:`backend.review.llm_client`."""

import sys

from backend.review import llm_client as _implementation

sys.modules[__name__] = _implementation
