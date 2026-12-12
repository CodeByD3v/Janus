"""Compatibility import for :mod:`backend.knowledge.corpus_eval`."""

import sys

from backend.knowledge import corpus_eval as _implementation

sys.modules[__name__] = _implementation
