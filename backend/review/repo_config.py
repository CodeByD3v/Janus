"""repo_config.py — per-repo configuration via janus.yaml."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from backend.runtime.config import ModelConfig


@dataclass
class CheckConfig:
    """A single validation check from janus.yaml."""
    name: str
    command: str | list[str]
    timeout: int = 60  # Seconds

@dataclass
class RepoConfig:
    """Parsed janus.yaml. All fields have sensible defaults."""
    checks: list[CheckConfig] = field(default_factory=list)
    language: str = ""  # Auto-detected if empty (Phase 3)
    test_patterns: list[str] = field(
        default_factory=lambda: ["tests", "testing", "test", "__tests__", "spec"]
    )
    # Phase 5 — per-repo model configuration (BYOK)
    model_provider: str = ""  # e.g. "openai", "anthropic"; empty = server default
    model_name: str = ""      # e.g. "gpt-4o", "claude-sonnet-4-20250514"; empty = server default
    # Phase 7 — auto-merge configuration
    auto_merge: bool = False  # Must be explicitly opted in
    apply_patch: bool = False  # Publish validated fixes; separate base-branch opt-in
    trigger: str = "manual"  # Manual comments or automatic PR events
    auto_merge_branches: list[str] = field(default_factory=list)  # e.g. ["dependabot/*"]
    auto_merge_authors: list[str] = field(default_factory=list)  # Trusted authors for auto-merge

    @classmethod
    def from_yaml(cls, path: Path) -> RepoConfig:
        """Load janus.yaml and reject malformed validation or merge policy."""
        try:
            with path.open(encoding="utf-8") as config:
                content = config.read(65_537)
            if len(content) > 65_536:
                raise ValueError("janus.yaml exceeds the configuration size limit")
            raw: dict[str, Any] = yaml.safe_load(content) or {}
        except (OSError, UnicodeError, yaml.YAMLError):
            raise ValueError("janus.yaml could not be read as YAML") from None
        return cls.from_mapping(raw)

    @classmethod
    def from_mapping(cls, raw: Any) -> RepoConfig:
        if not isinstance(raw, dict):
            raise ValueError("janus.yaml must contain a mapping")

        validation = raw.get("validation", {})
        if not isinstance(validation, dict) or not isinstance(validation.get("checks", []), list):
            raise ValueError("validation.checks must be a list")
        checks = []
        for check in validation.get("checks", []):
            if not isinstance(check, dict):
                raise ValueError("Each validation check must be a mapping")
            name = check.get("name")
            command = check.get("command")
            timeout = check.get("timeout", 60)
            if not isinstance(name, str) or not name.strip():
                raise ValueError("Each validation check needs a name")
            if not (
                (isinstance(command, str) and command.strip())
                or (isinstance(command, list) and command and all(isinstance(arg, str) for arg in command))
            ):
                raise ValueError("Each validation check needs a command or argument list")
            if type(timeout) is not int or not 1 <= timeout <= 3600:
                raise ValueError("Validation timeouts must be between 1 and 3600 seconds")
            checks.append(CheckConfig(name, command, timeout))

        tests_section = raw.get("tests", {})
        configured_test_patterns = (
            tests_section.get("directories", [])
            if isinstance(tests_section, dict)
            else []
        )
        test_patterns = raw.get("test_patterns", configured_test_patterns)
        if not isinstance(test_patterns, list) or not all(isinstance(item, str) for item in test_patterns):
            test_patterns = ["tests", "testing", "test", "__tests__", "spec"]

        # Model configuration from janus.yaml's 'model' section:
        #   model:
        #     provider: openai
        #     name: gpt-4o
        model_section = raw.get("model", {})
        if not isinstance(model_section, dict):
            model_section = {}

        # Auto-merge configuration from janus.yaml:
        #   auto_merge: true
        #   auto_merge_branches: ["dependabot/*"]
        #   auto_merge_authors: ["dependabot[bot]"]
        auto_merge_branches = raw.get("auto_merge_branches", [])
        if not isinstance(auto_merge_branches, list) or not all(isinstance(branch, str) and branch for branch in auto_merge_branches):
            raise ValueError("auto_merge_branches must be a list of nonempty strings")
        auto_merge_authors = raw.get("auto_merge_authors", [])
        if not isinstance(auto_merge_authors, list) or not all(isinstance(author, str) and author for author in auto_merge_authors):
            raise ValueError("auto_merge_authors must be a list of nonempty strings")
        if type(raw.get("auto_merge", False)) is not bool:
            raise ValueError("auto_merge must be a boolean")
        if type(raw.get("apply_patch", False)) is not bool:
            raise ValueError("apply_patch must be a boolean")
        trigger = raw.get("trigger", "manual")
        if trigger not in ("manual", "automatic"):
            raise ValueError("trigger must be manual or automatic")

        return cls(
            checks=checks,
            language=str(raw.get("language", "")),
            test_patterns=[str(item) for item in test_patterns],
            model_provider=str(model_section.get("provider", "")),
            model_name=model_section.get("name", ""),
            auto_merge=bool(raw.get("auto_merge", False)),
            apply_patch=raw.get("apply_patch", False),
            trigger=trigger,
            auto_merge_branches=[str(b) for b in auto_merge_branches],
            auto_merge_authors=[str(a) for a in auto_merge_authors],
        )

    def to_model_config(self) -> ModelConfig | None:
        """Convert the repo's model settings to a ModelConfig, or None
        if no model override is specified.

        API-request-level ModelConfig takes precedence over this —
        callers should check the request config first.
        """
        if not self.model_provider and not self.model_name:
            return None
        return ModelConfig(
            provider=self.model_provider or "google",
            model=self.model_name,
        )

def load_repo_config(repo_dir: str) -> RepoConfig:
    """Load janus.yaml from a repo, or return defaults."""
    root = Path(repo_dir).resolve()
    path = root / "janus.yaml"
    if path.exists():
        if not path.resolve().is_relative_to(root):
            raise ValueError("janus.yaml must stay inside the repository")
        return RepoConfig.from_yaml(path)
    return RepoConfig()
