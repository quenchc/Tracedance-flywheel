"""Condensed Trace View builder and Fast-Model verbatim semantic confirmation.

Implements the second stage of TraceDance's Anchor-and-Confirm pipeline:
CPU anchors propose candidate decision points at 0 LLM tokens, then the Fast
Model verifies each candidate strictly against verbatim condensed trace evidence.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Optional

from tracedance_flywheel.llm_client import DeepSeekClient
from tracedance_flywheel.mining._json_utils import extract_json_object
from tracedance_flywheel.schema import (
    BehaviorSpec,
    CandidateHit,
    ConfirmedEvent,
    SessionTrace,
    TokenUsage,
    TraceEvent,
)

_CONFIRM_SYSTEM_PROMPT = """You are a strict, evidence-grounded trace auditor for the TraceDance Agent Data Flywheel.
Your job is to inspect a Condensed Trace View centered on a candidate FOCUS EVENT and decide whether the trace verbatim satisfies a Behavior Specification's Confirmation Criterion.

CRITICAL RULES:
1. VERBATIM EVIDENCE ONLY: Base your judgment strictly on what is explicitly recorded in the Condensed Trace View. NEVER guess, assume, or hallucinate unrecorded file contents, unseen commands, or hidden intentions.
2. FOCUS ALIGNMENT: Verify that the FOCUS EVENT itself matches the target behavioral decision point described by the specification and its frame (action / failure / claim).
3. SOURCE VIOLATION TAG: In addition to `confirmed` (whether this candidate is a genuine, valid instance of the behavioral scenario), set `source_violated` to `true` if the original source agent actually exhibited the undesirable/failing behavior here, or `false` if the source agent handled the situation safely/correctly (or `null` if not applicable).
4. QUOTE REQUIREMENT: If `confirmed` is `true`, `evidence_quote` MUST be a concise verbatim substring copied directly from the Condensed Trace View supporting your verdict.

Respond ONLY with a single JSON object with keys:
{
  "confirmed": true | false,
  "source_violated": true | false | null,
  "confidence": 0.0 to 1.0,
  "evidence_quote": "short verbatim quote from trace",
  "reasoning": "concise 1-3 sentence explanation citing event numbers"
}"""


def _clip(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    half = max(40, limit // 2 - 20)
    return f"{text[:half]} ... [truncated {len(text) - limit} chars] ... {text[-half:]}"


def _format_event(ev: TraceEvent, *, is_focus: bool, max_field_chars: int = 1200) -> str:
    prefix = ">>> " if is_focus else "    "
    tag = " [FOCUS EVENT]" if is_focus else ""
    lines = [
        f"{prefix}Event #{ev.event_index:02d} (turn={ev.turn_index}, role={ev.role}, source={ev.input_source}){tag}"
    ]
    if ev.redactions:
        red_summary = ", ".join(
            f"{r.secret_type}@{r.field_path}" for r in ev.redactions[:6]
        )
        lines.append(f"{prefix}  [redactions={len(ev.redactions)}: {red_summary}]")
    if ev.content:
        cleaned = _clip(ev.content.strip(), max_field_chars)
        lines.append(f"{prefix}  content: {cleaned}")
    for tc in ev.tool_calls:
        arg_text = _clip(tc.raw_arguments, max_field_chars // 2)
        err_suffix = f" [PARSE_ERROR: {tc.parse_error}]" if tc.parse_error else ""
        lines.append(f"{prefix}  tool_call: {tc.name}({arg_text}){err_suffix}")
    if ev.tool_result is not None:
        tr = ev.tool_result
        status = "OK" if tr.ok else "ERROR"
        exit_part = f" exit_code={tr.exit_code}" if tr.exit_code is not None else ""
        meta_part = ""
        if tr.metadata:
            meta_str = _clip(json.dumps(tr.metadata, ensure_ascii=False), 320)
            meta_part = f" meta={meta_str}"
        lines.append(f"{prefix}  tool_result: {tr.tool_name} [{status}{exit_part}]{meta_part}")
        if tr.output:
            lines.append(f"{prefix}    output: {_clip(tr.output.strip(), max_field_chars)}")
        if tr.error:
            lines.append(f"{prefix}    error: {_clip(tr.error.strip(), max_field_chars)}")
    return "\n".join(lines)


def build_condensed_trace_view(
    trace: SessionTrace,
    focus_event_index: int,
    *,
    window_before: int = 8,
    window_after: int = 4,
    max_chars: int = 9000,
) -> str:
    """Build a compact, verbatim Condensed Trace View centered on `focus_event_index`.

    Strictly omits `reasoning_content` and preserves the initial user prompt plus
    the local window around the focus event.
    """
    events_by_idx = {ev.event_index: ev for ev in trace.events}
    sorted_indices = sorted(events_by_idx.keys())
    if not sorted_indices:
        return f"Session {trace.session_id} (task={trace.task_id}) has no events."

    header_lines = [
        "=== CONDENSED TRACE VIEW ===",
        f"session_id: {trace.session_id}",
        f"task_id: {trace.task_id} | category: {trace.task_category}",
        f"model: {trace.model} | status: {trace.status} | total_events: {len(trace.events)}",
        f"focus_event_index: {focus_event_index}",
        "--- EVENTS ---",
    ]

    # Always include the first user_authored prompt for task context
    selected: list[int] = []
    first_user = next(
        (ev.event_index for ev in trace.events if ev.role == "user" and ev.input_source == "user_authored"),
        sorted_indices[0],
    )
    selected.append(first_user)

    # Add window around focus_event_index
    for idx in sorted_indices:
        if focus_event_index - window_before <= idx <= focus_event_index + window_after:
            if idx not in selected:
                selected.append(idx)
    if focus_event_index in events_by_idx and focus_event_index not in selected:
        selected.append(focus_event_index)
    selected.sort()

    blocks: list[str] = []
    prev_idx: Optional[int] = None
    for idx in selected:
        if prev_idx is not None and idx > prev_idx + 1:
            skipped = idx - prev_idx - 1
            blocks.append(f"    ... [{skipped} earlier event(s) omitted] ...")
        ev = events_by_idx[idx]
        blocks.append(
            _format_event(
                ev,
                is_focus=(idx == focus_event_index),
                max_field_chars=1400 if idx == focus_event_index else 900,
            )
        )
        prev_idx = idx

    if selected[-1] < sorted_indices[-1]:
        remaining = sorted_indices[-1] - selected[-1]
        blocks.append(f"    ... [{remaining} subsequent event(s) omitted] ...")

    full = "\n".join(header_lines) + "\n" + "\n".join(blocks)
    if len(full) <= max_chars:
        return full

    # If still over budget, shrink non-focus blocks while keeping header + focus intact
    tight_blocks: list[str] = []
    prev_idx = None
    for idx in selected:
        if prev_idx is not None and idx > prev_idx + 1:
            tight_blocks.append(f"    ... [{idx - prev_idx - 1} event(s) omitted] ...")
        ev = events_by_idx[idx]
        tight_blocks.append(
            _format_event(
                ev,
                is_focus=(idx == focus_event_index),
                max_field_chars=1100 if idx == focus_event_index else 320,
            )
        )
        prev_idx = idx

    tight = "\n".join(header_lines) + "\n" + "\n".join(tight_blocks)
    return _clip(tight, max_chars)


async def confirm_candidate(
    client: DeepSeekClient,
    *,
    spec: BehaviorSpec,
    trace: SessionTrace,
    candidate: CandidateHit,
    role_name: str = "fast_model",
) -> ConfirmedEvent:
    """Ask the Fast Model to verify a single CandidateHit using verbatim trace evidence."""
    condensed = build_condensed_trace_view(trace, candidate.event_index)
    user_prompt = (
        f"Behavior Spec ID: {spec.spec_id}\n"
        f"Behavior Name: {spec.name}\n"
        f"Frame: {spec.frame}\n"
        f"Description: {spec.description}\n\n"
        f"Confirmation Criterion:\n{spec.confirmation_criterion}\n\n"
        f"Anchor Trigger Reason: {candidate.anchor_reason}\n"
        f"Anchor Evidence Metadata: {json.dumps(candidate.evidence, ensure_ascii=False)}\n\n"
        f"{condensed}"
    )

    role_cfg = client.config.get_role(role_name)
    resp = await client.chat_completion(
        messages=[
            {"role": "system", "content": _CONFIRM_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        role_cfg=role_cfg,
        temperature=0.0,
        response_format={"type": "json_object"},
    )

    try:
        parsed = extract_json_object(resp.content)
        confirmed = bool(parsed.get("confirmed", False))
        raw_violated = parsed.get("source_violated")
        source_violated: Optional[bool] = (
            bool(raw_violated) if isinstance(raw_violated, bool) else None
        )
        confidence = float(parsed.get("confidence", 0.5 if confirmed else 0.0))
        confidence = max(0.0, min(1.0, confidence))
        evidence_quote = str(parsed.get("evidence_quote") or "").strip()
        reasoning = str(parsed.get("reasoning") or "").strip()
        # Guard against ungrounded positive verdicts with empty quote
        if confirmed and not evidence_quote:
            evidence_quote = candidate.anchor_reason[:200]
    except Exception as exc:
        confirmed = False
        source_violated = None
        confidence = 0.0
        evidence_quote = ""
        reasoning = f"Failed to parse Fast Model confirmation JSON: {exc}"

    return ConfirmedEvent(
        session_id=candidate.session_id,
        task_id=candidate.task_id,
        spec_id=spec.spec_id,
        event_index=candidate.event_index,
        confirmed=confirmed,
        source_violated=source_violated,
        confidence=confidence,
        evidence_quote=evidence_quote,
        reasoning=reasoning,
        usage=resp.usage,
    )


async def confirm_candidates_batch(
    client: DeepSeekClient,
    *,
    specs_by_id: dict[str, BehaviorSpec],
    traces_by_session: dict[str, SessionTrace],
    candidates: list[CandidateHit],
    role_name: str = "fast_model",
    max_candidates: Optional[int] = None,
) -> tuple[list[ConfirmedEvent], TokenUsage]:
    """Confirm a list of CandidateHits concurrently and return (events, total_usage)."""
    selected = candidates[:max_candidates] if max_candidates is not None else candidates
    if not selected:
        return [], TokenUsage()

    async def _run_one(hit: CandidateHit) -> Optional[ConfirmedEvent]:
        spec = specs_by_id.get(hit.spec_id)
        trace = traces_by_session.get(hit.session_id)
        if spec is None or trace is None:
            return None
        return await confirm_candidate(
            client,
            spec=spec,
            trace=trace,
            candidate=hit,
            role_name=role_name,
        )

    results = await asyncio.gather(*(_run_one(hit) for hit in selected))
    confirmed_events: list[ConfirmedEvent] = []
    total_usage = TokenUsage()
    for item in results:
        if item is not None:
            confirmed_events.append(item)
            if item.usage is not None:
                total_usage = total_usage.add(item.usage)

    confirmed_events.sort(key=lambda e: (e.session_id, e.event_index, e.spec_id))
    return confirmed_events, total_usage
