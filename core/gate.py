"""Compatibility import for :mod:`backend.sandbox.gate`."""

import sys

from backend.sandbox import gate as _implementation
from backend.sandbox.gate import (
    run_candidate_test as run_candidate_test,
)
from backend.sandbox.gate import (
    run_full_gate as run_full_gate,
)
from backend.sandbox.gate import (
    run_linter as run_linter,
)
from backend.sandbox.gate import (
    run_security_scan as run_security_scan,
)
from backend.sandbox.gate import (
    run_tests as run_tests,
)
from backend.sandbox.gate import (
    run_type_check as run_type_check,
)
from backend.sandbox.gate import (
    sandbox_copy as sandbox_copy,
)
from backend.sandbox.gate import (
    write_candidate_test as write_candidate_test,
)

if __name__ == "__main__":
    _implementation.main()
else:
    sys.modules[__name__] = _implementation
