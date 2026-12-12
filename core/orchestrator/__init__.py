"""Compatibility import for :mod:`backend.review.orchestrator`."""

import sys
from importlib import import_module

from backend.review import orchestrator as _implementation

sys.modules[__name__] = _implementation
for _name in ('agent_output', 'agent_turn', 'circuit_breaker', 'cli', 'counterexample', 'debate_loop', 'events', 'models', 'persistence', 'verdict'):
    sys.modules[f"{__name__}.{_name}"] = import_module(f"{_implementation.__name__}.{_name}")
