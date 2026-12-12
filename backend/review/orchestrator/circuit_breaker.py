"""Circuit breaker for LLM API calls."""

from __future__ import annotations

import threading
import time

from backend.runtime.observability import get_logger, metrics

logger = get_logger(__name__)


class CircuitBreaker:
    """Simple circuit breaker for LLM API calls.

    States:
    - closed: requests flow normally
    - open: requests fail fast (after N consecutive failures)
    - half_open: allow one probe request after cooldown

    This prevents holding worker capacity on doomed retries during a
    sustained outage.
    """

    def __init__(
        self,
        failure_threshold: int = 5,
        cooldown_seconds: float = 60.0,
    ) -> None:
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self._state = "closed"
        self._consecutive_failures = 0
        self._last_failure_time: float = 0.0
        self._probe_in_flight = False
        self._lock = threading.Lock()

    @property
    def state(self) -> str:
        with self._lock:
            return self._refresh_state_locked()

    def _refresh_state_locked(self) -> str:
        if self._state == "open":
            elapsed = time.monotonic() - self._last_failure_time
            if elapsed >= self.cooldown_seconds:
                self._state = "half_open"
                self._probe_in_flight = False
                metrics.circuit_breaker_state = "half_open"
                logger.info("circuit_breaker_half_open", elapsed=elapsed, cooldown=self.cooldown_seconds)
        return self._state

    def record_success(self) -> None:
        with self._lock:
            previous_state = self._state
            self._state = "closed"
            self._consecutive_failures = 0
            self._probe_in_flight = False
            if previous_state != "closed":
                logger.info("circuit_breaker_closed", previous_state=previous_state)
            metrics.circuit_breaker_state = "closed"

    def record_failure(self) -> None:
        with self._lock:
            self._consecutive_failures += 1
            self._last_failure_time = time.monotonic()
            self._probe_in_flight = False
            if self._state == "half_open" or self._consecutive_failures >= self.failure_threshold:
                opened = self._state != "open"
                self._state = "open"
                if opened:
                    logger.warning(
                        "circuit_breaker_open",
                        consecutive_failures=self._consecutive_failures,
                        threshold=self.failure_threshold,
                    )
                    metrics.circuit_breaker_opens.inc()
                    metrics.circuit_breaker_state = "open"

    def allow_request(self) -> bool:
        with self._lock:
            state = self._refresh_state_locked()
            if state == "closed":
                return True
            if state != "half_open" or self._probe_in_flight:
                return False
            self._probe_in_flight = True
            return True
