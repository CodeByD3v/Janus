"""Compatibility import for :mod:`backend.worker.service`."""

import sys

from backend.worker import service as _implementation

if __name__ == "__main__":
    _implementation.main()
else:
    sys.modules[__name__] = _implementation
