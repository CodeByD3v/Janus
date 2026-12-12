"""
config.py — centralized, environment-driven configuration.

Every module imports settings from here. No other module reads os.getenv
directly. Required secrets are validated at import time and fail fast with
a clear error if missing. Non-secret defaults (e.g. MAX_ROUNDS) have sane
values that can be overridden via environment variables.

Usage:
    from backend.runtime.config import settings
    model = settings.MODEL
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

# ---------------------------------------------------------------------------
# Model configuration for BYOK (Bring-Your-Own-Key) — Phase 5
# ---------------------------------------------------------------------------

# Valid provider names for ModelConfig. "google" uses the internal KeyPool;
# all others route through ADK's LiteLlm wrapper backed by the litellm library.
SUPPORTED_PROVIDERS = frozenset({
    "google", "openai", "anthropic", "groq", "nvidia", "cohere", "ollama",
})


@dataclass
class ModelConfig:
    """Per-debate LLM provider + model selection.

    This is a pure data container — it does not import or construct any
    model objects. The debate engine treats it as opaque configuration
    (Hard Rule 12: user's model choice is invisible to the debate loop).

    provider: "google" (default, uses KeyPool), or any litellm-supported
              provider name (openai, anthropic, groq, etc.)
    model:    Model name within the provider (e.g. "gemini-2.5-flash",
              "claude-sonnet-4-20250514", "gpt-4o")
    api_key:  BYOK API key for non-Google providers. Never logged or
              persisted in plaintext (Hard Rule 5).
    """

    provider: str = "google"
    model: str = ""  # Empty → falls back to settings.MODEL
    api_key: str = ""  # BYOK key; empty → use server-side key

    def effective_model(self, default: str) -> str:
        """Return the model name to use, falling back to the given default."""
        return self.model or default

    @property
    def is_google(self) -> bool:
        return self.provider == "google"


def _require(name: str) -> str:
    """Read a required env var; crash immediately if missing."""
    value = os.environ.get(name)
    if not value:
        print(
            f"FATAL: required environment variable {name!r} is not set. "
            f"Set it before starting the service.",
            file=sys.stderr,
        )
        sys.exit(1)
    return value


def _optional(name: str, default: str) -> str:
    """Read an optional env var with a non-secret default."""
    return os.environ.get(name, default)


def _optional_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return int(raw)
    except ValueError:
        print(
            f"WARNING: env var {name!r} has non-integer value {raw!r}, using default {default}",
            file=sys.stderr,
        )
        return default


def _optional_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        return float(raw)
    except ValueError:
        print(
            f"WARNING: env var {name!r} has non-numeric value {raw!r}, using default {default}",
            file=sys.stderr,
        )
        return default


@dataclass(frozen=True)
class Settings:
    """Immutable settings container. Constructed once at import time."""

    # --- LLM ---
    MODEL: str = field(default_factory=lambda: _optional("ADV_REVIEW_MODEL", "gemini-2.5-flash"))
    # Singular kept working as a one-key fallback — existing deployments
    # that only set GOOGLE_API_KEY are unaffected by the pool (GAP 15).
    GOOGLE_API_KEY: str = field(default_factory=lambda: _optional("GOOGLE_API_KEY", ""))
    # Comma-separated list of keys for the KeyPool (backend/review/llm_client.py).
    # If unset, google_api_keys() below falls back to [GOOGLE_API_KEY].
    GOOGLE_API_KEYS: str = field(default_factory=lambda: _optional("GOOGLE_API_KEYS", ""))
    GOOGLE_API_KEY_COOLDOWN_SECONDS: float = field(
        default_factory=lambda: float(_optional("GOOGLE_API_KEY_COOLDOWN_SECONDS", "30"))
    )
    # BYOK: server-side fallback keys for non-Google providers.
    # Users can also provide per-request keys via the API (Enterprise tier).
    OPENAI_API_KEY: str = field(default_factory=lambda: _optional("OPENAI_API_KEY", ""))
    ANTHROPIC_API_KEY: str = field(default_factory=lambda: _optional("ANTHROPIC_API_KEY", ""))
    GROQ_API_KEY: str = field(default_factory=lambda: _optional("GROQ_API_KEY", ""))
    NVIDIA_API_KEY: str = field(default_factory=lambda: _optional("NVIDIA_API_KEY", ""))
    COHERE_API_KEY: str = field(default_factory=lambda: _optional("COHERE_API_KEY", ""))
    # Ollama is local and does not require an API key. Keep it opt-in so an
    # otherwise unconfigured worker does not claim it has an LLM available.
    OLLAMA_ENABLED: bool = field(
        default_factory=lambda: _optional("OLLAMA_ENABLED", "false").lower()
        in ("true", "1", "yes")
    )
    OLLAMA_API_BASE: str = field(
        default_factory=lambda: _optional("OLLAMA_API_BASE", "http://localhost:11434")
    )
    BYOK_ENCRYPTION_KEY: str = field(
        default_factory=lambda: _optional("BYOK_ENCRYPTION_KEY", "")
    )
    BYOK_PREVIOUS_ENCRYPTION_KEYS: str = field(
        default_factory=lambda: _optional("BYOK_PREVIOUS_ENCRYPTION_KEYS", "")
    )

    # --- Debate ---
    MAX_ROUNDS: int = field(default_factory=lambda: _optional_int("ADV_REVIEW_MAX_ROUNDS", 5))
    DEBATE_EVENTS_ENABLED: bool = field(
        default_factory=lambda: _optional("DEBATE_EVENTS_ENABLED", "true").lower() in ("true", "1", "yes")
    )
    CIRCUIT_BREAKER_FAILURE_THRESHOLD: int = field(
        default_factory=lambda: _optional_int("ADV_REVIEW_CIRCUIT_FAILURE_THRESHOLD", 5)
    )
    CIRCUIT_BREAKER_COOLDOWN_SECONDS: float = field(
        default_factory=lambda: _optional_float("ADV_REVIEW_CIRCUIT_COOLDOWN_SECONDS", 60.0)
    )
    APP_NAME: str = "adversarial_code_review"

    # --- Database ---
    PUBLIC_ONBOARDING_ENABLED: bool = field(default_factory=lambda: _optional("PUBLIC_ONBOARDING_ENABLED", "false").lower() in ("true", "1", "yes"))
    PUBLIC_BASE_URL: str = field(default_factory=lambda: _optional("PUBLIC_BASE_URL", ""))
    GITHUB_CLIENT_ID: str = field(default_factory=lambda: _optional("GITHUB_CLIENT_ID", ""))
    GITHUB_CLIENT_SECRET: str = field(default_factory=lambda: _optional("GITHUB_CLIENT_SECRET", ""))
    GITHUB_APP_SLUG: str = field(default_factory=lambda: _optional("GITHUB_APP_SLUG", ""))
    PUBLIC_PRIVACY_URL: str = field(default_factory=lambda: _optional("PUBLIC_PRIVACY_URL", ""))
    PUBLIC_TERMS_URL: str = field(default_factory=lambda: _optional("PUBLIC_TERMS_URL", ""))
    PUBLIC_ABUSE_CONTACT: str = field(default_factory=lambda: _optional("PUBLIC_ABUSE_CONTACT", ""))
    FREE_MONTHLY_REVIEWS: int = field(default_factory=lambda: _optional_int("FREE_MONTHLY_REVIEWS", 25))
    PRO_MONTHLY_REVIEWS: int = field(default_factory=lambda: _optional_int("PRO_MONTHLY_REVIEWS", 500))
    FREE_CONCURRENT_REVIEWS: int = field(default_factory=lambda: _optional_int("FREE_CONCURRENT_REVIEWS", 2))
    PRO_CONCURRENT_REVIEWS: int = field(default_factory=lambda: _optional_int("PRO_CONCURRENT_REVIEWS", 8))
    STRIPE_SECRET_KEY: str = field(default_factory=lambda: _optional("STRIPE_SECRET_KEY", ""))
    STRIPE_WEBHOOK_SECRET: str = field(default_factory=lambda: _optional("STRIPE_WEBHOOK_SECRET", ""))
    STRIPE_PRO_PRICE_ID: str = field(default_factory=lambda: _optional("STRIPE_PRO_PRICE_ID", ""))
    STRIPE_API_VERSION: str = field(default_factory=lambda: _optional("STRIPE_API_VERSION", "2026-11-18.endive"))

    DATABASE_URL: str = field(
        default_factory=lambda: _optional("DATABASE_URL", "sqlite:///./adversarial_code_review.db")
    )

    # --- Retrieval ---
    CHROMA_PERSIST_DIR: str = field(
        default_factory=lambda: _optional("CHROMA_PERSIST_DIR", "./chroma_store")
    )
    CHROMA_SERVER_URL: str = field(default_factory=lambda: _optional("CHROMA_SERVER_URL", ""))
    CHROMA_COLLECTION: str = field(
        default_factory=lambda: _optional("CHROMA_COLLECTION", "real_catch_examples")
    )
    SEED_DATA_PATH: str = field(
        default_factory=lambda: _optional(
            "SEED_DATA_PATH",
            str(PROJECT_ROOT / "data" / "real_catch_examples.seed.jsonl"),
        )
    )
    EMBEDDING_MODEL: str = field(
        default_factory=lambda: _optional("EMBEDDING_MODEL", "all-MiniLM-L6-v2")
    )

    # --- Repository-Context Retrieval (GAP 14) ---
    # Separate from the behavioral retrieval settings above — this tunes
    # backend/knowledge/repo_context.py's structural scan of the live sandboxed repo,
    # not the ChromaDB behavioral store.
    REPO_CONTEXT_MAX_FILES_SCANNED: int = field(
        default_factory=lambda: _optional_int("REPO_CONTEXT_MAX_FILES_SCANNED", 200)
    )
    REPO_CONTEXT_MAX_PRIOR_FIXES: int = field(
        default_factory=lambda: _optional_int("REPO_CONTEXT_MAX_PRIOR_FIXES", 5)
    )
    REPO_CONTEXT_MAX_TEST_SAMPLES: int = field(
        default_factory=lambda: _optional_int("REPO_CONTEXT_MAX_TEST_SAMPLES", 5)
    )
    REPO_CONTEXT_SNIPPET_CHARS: int = field(
        default_factory=lambda: _optional_int("REPO_CONTEXT_SNIPPET_CHARS", 400)
    )
    REPO_CONTEXT_GIT_TIMEOUT: int = field(
        default_factory=lambda: _optional_int("REPO_CONTEXT_GIT_TIMEOUT", 10)
    )
    REPO_CONTEXT_FIX_KEYWORDS: str = field(
        default_factory=lambda: _optional(
            "REPO_CONTEXT_FIX_KEYWORDS",
            "fix,bug,patch,issue,crash,regression,hotfix",
        )
    )
    # Common test-directory naming conventions, checked in order — the
    # first one that exists in the repo is used. Previously hardcoded to
    # "tests" only, which silently found zero samples on any repo using
    # a different (equally common) convention — verified concretely on a
    # real external repo, pytest-dev/pluggy, which uses "testing".
    REPO_CONTEXT_TEST_DIR_NAMES: str = field(
        default_factory=lambda: _optional(
            "REPO_CONTEXT_TEST_DIR_NAMES", "tests,testing,test"
        )
    )

    # --- Sandbox / Gate Execution ---
    SANDBOX_WORK_ROOT: str = field(default_factory=lambda: _optional("SANDBOX_WORK_ROOT", ""))
    SANDBOX_IMAGE: str = field(
        default_factory=lambda: _optional("SANDBOX_IMAGE", "adv-review-sandbox:latest")
    )
    SANDBOX_MEMORY_LIMIT: str = field(
        default_factory=lambda: _optional("SANDBOX_MEMORY_LIMIT", "512m")
    )
    SANDBOX_CPU_LIMIT: str = field(default_factory=lambda: _optional("SANDBOX_CPU_LIMIT", "1"))
    SANDBOX_PID_LIMIT: int = field(default_factory=lambda: _optional_int("SANDBOX_PID_LIMIT", 128))
    SANDBOX_TIMEOUT: int = field(default_factory=lambda: _optional_int("SANDBOX_TIMEOUT", 120))
    USE_CONTAINERIZED_GATE: bool = field(
        default_factory=lambda: (
            _optional("USE_CONTAINERIZED_GATE", "false").lower() in ("true", "1", "yes")
        )
    )

    # --- API ---
    API_HOST: str = field(default_factory=lambda: _optional("API_HOST", "0.0.0.0"))
    API_PORT: int = field(default_factory=lambda: _optional_int("API_PORT", 8000))
    RATE_LIMIT_REQUESTS: int = field(
        default_factory=lambda: _optional_int("RATE_LIMIT_REQUESTS", 60)
    )
    RATE_LIMIT_WINDOW_SECONDS: int = field(
        default_factory=lambda: _optional_int("RATE_LIMIT_WINDOW_SECONDS", 60)
    )
    # Comma-separated list of directories `repo_ref` is allowed to resolve
    # under. FAIL-CLOSED by design: empty means no repo_ref is accepted at
    # all, forcing an operator to explicitly opt in per deployment rather
    # than silently allowing arbitrary filesystem paths (see
    # api/schemas.py's repo_ref validator and backend/sandbox/path_safety.py).
    ALLOWED_REPO_ROOTS: str = field(
        default_factory=lambda: _optional("ALLOWED_REPO_ROOTS", "")
    )
    # Comma-separated admin API entries in the form key:operator_id. Empty
    # means no admin access is configured; admin endpoints fail closed.
    ADMIN_API_KEYS: str = field(
        default_factory=lambda: _optional("ADMIN_API_KEYS", "")
    )
    API_KEY_MIN_LENGTH: int = field(default_factory=lambda: _optional_int("API_KEY_MIN_LENGTH", 1))
    METRICS_BEARER_TOKEN: str = field(default_factory=lambda: _optional("METRICS_BEARER_TOKEN", ""))
    # Comma-separated allowed CORS origins, or "*" for any origin. Empty
    # disables CORS entirely (no cross-origin browser access). "*" is safe
    # here specifically because auth is header-based (X-API-Key), not
    # cookies — allow_credentials is always False, so there is nothing for
    # a malicious origin to ride on even with a wildcard.
    CORS_ALLOWED_ORIGINS: str = field(
        default_factory=lambda: _optional("CORS_ALLOWED_ORIGINS", "")
    )

    # --- Worker ---
    WORKER_POLL_INTERVAL: int = field(
        default_factory=lambda: _optional_int("WORKER_POLL_INTERVAL", 5)
    )
    WORKER_MAX_CONCURRENT: int = field(
        default_factory=lambda: _optional_int("WORKER_MAX_CONCURRENT", 4)
    )
    # Hard deadline for one async LLM/MCP agent call. This prevents a stalled
    # MCP subprocess or provider stream from keeping a debate task alive
    # forever; retry policy remains responsible for transient failures.
    LLM_CALL_TIMEOUT_SECONDS: int = field(
        default_factory=lambda: _optional_int("LLM_CALL_TIMEOUT_SECONDS", 180)
    )
    # A DebateSession stuck in status='running' with no activity (see
    # storage.db.sweep_zombie_sessions's docstring for exactly what
    # "activity" means) for longer than this is assumed to be a zombie
    # left behind by a crashed worker process, and is marked 'error'.
    ZOMBIE_SESSION_TIMEOUT_MINUTES: int = field(
        default_factory=lambda: _optional_int("ZOMBIE_SESSION_TIMEOUT_MINUTES", 30)
    )
    # A DebateSession stuck in status='queued' for longer than this is
    # assumed to have been enqueued while no worker was running (or all
    # workers crashed), and is marked 'error'. Separate from the running-
    # zombie timeout because the failure mode is different: the session
    # was never claimed at all, not abandoned mid-execution.
    QUEUED_SESSION_TIMEOUT_MINUTES: int = field(
        default_factory=lambda: _optional_int("QUEUED_SESSION_TIMEOUT_MINUTES", 60)
    )
    # How often the sweep runs, in seconds. Deliberately much less
    # frequent than WORKER_POLL_INTERVAL — this is a periodic
    # housekeeping pass over (usually zero) stuck sessions, not something
    # that needs to run every single poll cycle.
    ZOMBIE_SWEEP_INTERVAL_SECONDS: int = field(
        default_factory=lambda: _optional_int("ZOMBIE_SWEEP_INTERVAL_SECONDS", 300)
    )
    # Worker heartbeat file. The worker touches this file every poll
    # cycle to prove liveness. Docker healthcheck and k8s livenessProbe
    # check its mtime; if it's stale beyond a threshold the container
    # orchestrator restarts the worker automatically.
    WORKER_HEARTBEAT_FILE: str = field(
        default_factory=lambda: _optional(
            "WORKER_HEARTBEAT_FILE", "/tmp/janus_worker_heartbeat"
        )
    )

    # --- Observability ---
    LOG_LEVEL: str = field(default_factory=lambda: _optional("LOG_LEVEL", "INFO"))
    METRICS_ENABLED: bool = field(
        default_factory=lambda: (
            _optional("METRICS_ENABLED", "true").lower() in ("true", "1", "yes")
        )
    )
    # Off by default. See ROADMAP.md §2 — a real, unresolved finding where
    # a persistence call appeared to not complete within the full worker
    # process after a failed LLM call sequence, and even
    # asyncio.wait_for's own timeout mechanism did not fire, suggesting
    # the event loop itself may stop servicing callbacks in that
    # scenario. When enabled, writes raw, synchronous, immediately-
    # fsync'd trace lines around persistence calls to
    # DIAGNOSTIC_PERSIST_TRACE_PATH, bypassing the logging framework and
    # asyncio entirely — deliberately the most primitive possible
    # instrumentation, so it still produces a signal even if the
    # suspected event-loop issue would otherwise prevent normal logging
    # from being observed. Meant to be turned on only while actively
    # reproducing that specific issue, in a persistent terminal — not for
    # routine use, and not equivalent to a stack-level tool like py-spy
    # (see scripts/reproduce_persist_hang.sh), but useful as a first,
    # zero-dependency signal.
    DIAGNOSTIC_PERSIST_TRACE: bool = field(
        default_factory=lambda: (
            _optional("DIAGNOSTIC_PERSIST_TRACE", "false").lower() in ("true", "1", "yes")
        )
    )
    DIAGNOSTIC_PERSIST_TRACE_PATH: str = field(
        default_factory=lambda: _optional(
            "DIAGNOSTIC_PERSIST_TRACE_PATH", "/tmp/janus_persist_trace.log"
        )
    )

    # --- Notifications (GAP 17) ---
    # All optional — a debate with no PR reference and no webhook configured
    # (neither globally here nor per-request) behaves exactly as it did
    # before this feature existed. See backend/notifications/service.py.
    #
    # NOTE: these were missing from this file even though
    # backend/notifications/service.py already depended on all four — any call to
    # post_github_pr_comment() or post_webhook() would have raised
    # AttributeError. Found and fixed while auditing this checkout.
    GITHUB_TOKEN: str = field(default_factory=lambda: _optional("GITHUB_TOKEN", ""))
    GITHUB_API_URL: str = field(
        default_factory=lambda: _optional("GITHUB_API_URL", "https://api.github.com")
    )
    GITHUB_WEBHOOK_SECRET: str = field(
        default_factory=lambda: _optional("GITHUB_WEBHOOK_SECRET", "")
    )
    # Fallback used only when a request doesn't set its own webhook_url.
    DEFAULT_WEBHOOK_URL: str = field(
        default_factory=lambda: _optional("DEFAULT_WEBHOOK_URL", "")
    )
    NOTIFICATION_TIMEOUT_SECONDS: int = field(
        default_factory=lambda: _optional_int("NOTIFICATION_TIMEOUT_SECONDS", 10)
    )

    # --- GitHub App (Phase 6) ---
    GITHUB_APP_ID: str = field(
        default_factory=lambda: _optional("GITHUB_APP_ID", "")
    )
    GITHUB_APP_PRIVATE_KEY: str = field(
        default_factory=lambda: _optional("GITHUB_APP_PRIVATE_KEY", "")
    )
    GITHUB_APP_JWT_TTL_SECONDS: int = field(
        default_factory=lambda: _optional_int("GITHUB_APP_JWT_TTL_SECONDS", 540)
    )
    GITHUB_TOKEN_CACHE_SKEW_SECONDS: int = field(
        default_factory=lambda: _optional_int("GITHUB_TOKEN_CACHE_SKEW_SECONDS", 60)
    )
    GITHUB_REPO_CACHE_DIR: str = field(
        default_factory=lambda: _optional("GITHUB_REPO_CACHE_DIR", "/tmp/janus-github-repos")
    )
    GITHUB_WEBHOOK_SECRET_REQUIRED: bool = field(
        default_factory=lambda: (
            _optional("GITHUB_WEBHOOK_SECRET_REQUIRED", "true").lower()
            in ("true", "1", "yes")
        )
    )

    # --- MCP Server ---
    MCP_SERVER_SCRIPT: str = field(
        default_factory=lambda: _optional(
            "MCP_SERVER_SCRIPT",
            str((PROJECT_ROOT / "mcp_server" / "server.py").resolve()),
        )
    )

    def allowed_repo_roots(self) -> list[str]:
        """Resolved list of directories repo_ref may live under. Empty
        list means fail-closed — no repo_ref is accepted until an
        operator explicitly configures this."""
        if not self.ALLOWED_REPO_ROOTS:
            return []
        return [r.strip() for r in self.ALLOWED_REPO_ROOTS.split(",") if r.strip()]

    def cors_origins(self) -> list[str]:
        """Resolved list of allowed CORS origins. Empty list means CORS
        is not enabled at all."""
        if not self.CORS_ALLOWED_ORIGINS:
            return []
        return [o.strip() for o in self.CORS_ALLOWED_ORIGINS.split(",") if o.strip()]

    def google_api_keys(self) -> list[str]:
        """Resolved list of keys for the KeyPool.

        GOOGLE_API_KEYS (comma-separated) takes precedence if set; falls
        back to a single-item list from GOOGLE_API_KEY; empty list if
        neither is configured.
        """
        if self.GOOGLE_API_KEYS:
            return [k.strip() for k in self.GOOGLE_API_KEYS.split(",") if k.strip()]
        if self.GOOGLE_API_KEY:
            return [self.GOOGLE_API_KEY]
        return []

    def byok_api_key(self, model_config: ModelConfig) -> str:
        """Resolve the API key for a non-Google provider.

        Priority:
        1. User-provided key in model_config.api_key (Enterprise BYOK)
        2. Server-side env var (OPENAI_API_KEY, ANTHROPIC_API_KEY, etc.)
        3. Empty string (will fail at the provider's client level)
        """
        if model_config.api_key:
            return model_config.api_key

        _env_key_map = {
            "openai": self.OPENAI_API_KEY,
            "anthropic": self.ANTHROPIC_API_KEY,
            "groq": self.GROQ_API_KEY,
            "nvidia": self.NVIDIA_API_KEY,
            "cohere": self.COHERE_API_KEY,
        }
        return _env_key_map.get(model_config.provider, "")

    def has_llm_credentials(self) -> bool:
        """Return whether at least one server-managed provider credential exists."""
        return self.OLLAMA_ENABLED or bool(self.google_api_keys()) or any(
            (
                self.OPENAI_API_KEY,
                self.ANTHROPIC_API_KEY,
                self.GROQ_API_KEY,
                self.NVIDIA_API_KEY,
                self.COHERE_API_KEY,
            )
        )

    def validate_for_api(self) -> None:
        """Validate settings required for the API server. Call at startup."""
        if not self.DATABASE_URL:
            raise ValueError("DATABASE_URL is required for the API server")
        billing = (self.STRIPE_SECRET_KEY, self.STRIPE_WEBHOOK_SECRET, self.STRIPE_PRO_PRICE_ID)
        if any(billing) and not all(billing):
            raise ValueError("Stripe requires a secret key, webhook signing secret, and Pro price ID")
        if self.PUBLIC_ONBOARDING_ENABLED:
            from urllib.parse import urlsplit

            for name in ("PUBLIC_BASE_URL", "PUBLIC_PRIVACY_URL", "PUBLIC_TERMS_URL"):
                url = urlsplit(getattr(self, name))
                if url.scheme != "https" or not url.netloc or url.username or url.query or url.fragment:
                    raise ValueError(f"{name} must be an absolute HTTPS URL")
            for name in ("GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET", "GITHUB_APP_SLUG",
                         "GITHUB_APP_ID", "GITHUB_APP_PRIVATE_KEY", "GITHUB_WEBHOOK_SECRET",
                         "PUBLIC_ABUSE_CONTACT", "BYOK_ENCRYPTION_KEY"):
                if not getattr(self, name):
                    raise ValueError(f"{name} is required for public onboarding")

    def validate_for_worker(self) -> None:
        """Validate settings required for the worker. Call at startup."""
        if not self.DATABASE_URL:
            raise ValueError("DATABASE_URL is required for the worker")
        mcp_script = Path(self.MCP_SERVER_SCRIPT).expanduser().resolve()
        if not mcp_script.is_file():
            raise ValueError(
                f"MCP_SERVER_SCRIPT must point to an existing file: {mcp_script}"
            )
        if not self.has_llm_credentials():
            raise ValueError(
                "At least one LLM provider credential is required for the worker "
                "to call the LLM API — configure Google, OpenAI, Anthropic, "
                "Groq, NVIDIA, or Cohere credentials"
            )

    def validate_for_debate(self) -> None:
        """Validate settings required to run a debate."""
        if not self.has_llm_credentials():
            raise ValueError(
                "At least one LLM provider credential is required to run debates"
            )


    def __post_init__(self) -> None:
        """Reject unsafe debate-control values instead of silently degrading."""
        if not 1 <= self.API_KEY_MIN_LENGTH <= 1024:
            raise ValueError("API_KEY_MIN_LENGTH must be between 1 and 1024")
        for name in ("FREE_MONTHLY_REVIEWS", "PRO_MONTHLY_REVIEWS", "FREE_CONCURRENT_REVIEWS", "PRO_CONCURRENT_REVIEWS"):
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be positive")
        if self.MAX_ROUNDS < 1:
            raise ValueError("ADV_REVIEW_MAX_ROUNDS must be at least 1")
        if self.CIRCUIT_BREAKER_FAILURE_THRESHOLD < 1:
            raise ValueError("ADV_REVIEW_CIRCUIT_FAILURE_THRESHOLD must be at least 1")
        if self.CIRCUIT_BREAKER_COOLDOWN_SECONDS < 0:
            raise ValueError("ADV_REVIEW_CIRCUIT_COOLDOWN_SECONDS cannot be negative")


# Singleton — constructed once at import time.
settings = Settings()
