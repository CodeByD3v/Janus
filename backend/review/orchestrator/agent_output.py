"""Validate the final response contract without treating surrounding prose as output."""

from __future__ import annotations

import json
import re
from typing import Any, TypeVar

from pydantic import BaseModel, ConfigDict, StrictStr

from backend.review.orchestrator.models import ReviewerVerdict

_JSON_FENCE = re.compile(r"^```json[ \t]*\r?\n(.*?)\r?\n```[ \t]*$", re.IGNORECASE | re.MULTILINE | re.DOTALL)


class ReviewOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verdict: ReviewerVerdict
    final_answer: StrictStr


class PatchOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    replacement_code: StrictStr | None
    final_answer: StrictStr


_Output = TypeVar("_Output", bound=BaseModel)


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate output field")
    return fields


def parse_agent_output(response: str, schema: type[_Output]) -> _Output | None:
    """Read a JSON object, or a single JSON fence ending the final event."""
    fences = list(_JSON_FENCE.finditer(response))
    if len(fences) > 1 or (fences and response[fences[0].end():].strip()):
        return None
    try:
        return schema.model_validate(json.loads(fences[0].group(1) if fences else response, object_pairs_hook=_unique_fields))
    except (ValueError, RecursionError):
        return None
