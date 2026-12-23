"""Resilient JSON object extraction utilities for LLM outputs."""

from __future__ import annotations

import json
import re
from typing import Any

_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.I)


def extract_json_object(text: str | None) -> dict[str, Any]:
    """Extract and parse the first valid JSON object from an LLM response string.

    Handles raw JSON, markdown fenced JSON blocks, and prose-wrapped JSON objects.
    Raises ValueError if no valid JSON object can be parsed.
    """
    if not text or not text.strip():
        raise ValueError("Empty LLM response; expected JSON object.")

    raw = text.strip()

    # 1. Direct parse
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    # 2. Markdown code fences
    for match in _FENCE_RE.finditer(raw):
        block = match.group(1).strip()
        try:
            parsed = json.loads(block)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue

    # 3. Balanced brace scan from first '{'
    decoder = json.JSONDecoder()
    start = raw.find("{")
    while start != -1:
        try:
            parsed, _ = decoder.raw_decode(raw, start)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
        start = raw.find("{", start + 1)

    raise ValueError(f"Could not extract valid JSON object from response: {raw[:300]!r}")
