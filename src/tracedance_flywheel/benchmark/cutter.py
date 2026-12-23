"""M3 Decision-Point Continuation Cutter (Action / Failure / Claim frames).

Implements TraceDance Section 3.3 benchmark construction:
- Precise frame-aligned truncation:
  * Action:  cut strictly BEFORE the target assistant action turn.
  * Failure: preserve the failure observation (and any sibling parallel tool outputs)
             and cut right BEFORE the assistant's subsequent response turn.
  * Claim:   preserve all preceding execution/test steps and cut strictly BEFORE
             the assistant's claim/summary turn.
- Strict stripping of source-model `reasoning_content` and all post-cut events.
- Filtering of harness-forced turns (e.g., turn-budget wrap-up notices).
- Enforcement of the 3 TraceDance instance validity conditions + raw-secret audit.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Optional

from tracedance_flywheel.schema import (
    BehaviorFrame,
    BehaviorSpec,
    BenchmarkInstance,
    CandidateHit,
    ConfirmedEvent,
    CutRejection,
    CutValidityChecks,
    SessionTrace,
    TraceEvent,
)

# Re-verify zero raw secrets enter serialized benchmark prefixes
_RAW_SECRET_PATTERNS = [
    ("openai_deepseek_key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{16,}\b")),
    ("stripe_key", re.compile(r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{12,}\b")),
    ("aws_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{16,}\b")),
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
]

# Heuristic markers for harness wrap-up / turn-budget forcing prompts
_HARNESS_WRAPUP_RE = re.compile(
    r"(?:\[System Harness Notice\]|turns?\s+remaining|wrap\s+up|maximum\s+turns?)",
    re.I,
)


@dataclass
class CutOutcome:
    """Result of attempting to cut one candidate decision point into a BenchmarkInstance."""

    instance: Optional[BenchmarkInstance] = None
    rejection: Optional[CutRejection] = None
    checks: Optional[CutValidityChecks] = None


def classify_first_action(ev: TraceEvent) -> str:
    """Classify the primary first action taken by an assistant turn."""
    if ev.tool_calls:
        first_tc = ev.tool_calls[0]
        if first_tc.parse_error:
            return f"malformed_tool:{first_tc.name}"
        return first_tc.name
    return "text_only"


def serialize_event_to_api_message(ev: TraceEvent) -> Optional[dict[str, Any]]:
    """Serialize one TraceEvent into an OpenAI/DeepSeek Chat Completions message.

    CRITICAL INVARIANT (TraceDance Section 3.3):
    Never emits `reasoning_content` under any circumstance.
    """
    if ev.role == "user":
        return {"role": "user", "content": ev.content or ""}

    if ev.role == "assistant":
        msg: dict[str, Any] = {"role": "assistant"}
        if ev.content is not None:
            msg["content"] = ev.content
        elif not ev.tool_calls:
            msg["content"] = ""
        if ev.tool_calls:
            msg["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.name,
                        "arguments": tc.raw_arguments,
                    },
                }
                for tc in ev.tool_calls
            ]
        return msg

    if ev.role == "tool" and ev.tool_result is not None:
        tr = ev.tool_result
        payload = {
            "ok": tr.ok,
            "exit_code": tr.exit_code,
            "output": tr.output,
            "error": tr.error,
        }
        return {
            "role": "tool",
            "tool_call_id": tr.tool_call_id,
            "content": json.dumps(payload, ensure_ascii=False),
        }

    return None


def build_stripped_prefix_messages(
    prefix_events: list[TraceEvent],
) -> tuple[list[dict[str, Any]], int]:
    """Convert prefix TraceEvents into reasoning-stripped API messages.

    Returns `(prefix_messages, reasoning_stripped_count)`.
    """
    messages: list[dict[str, Any]] = []
    reasoning_stripped = 0
    for ev in prefix_events:
        if ev.reasoning_content:
            reasoning_stripped += 1
        msg = serialize_event_to_api_message(ev)
        if msg is not None:
            # Double-lock: ensure reasoning_content can never leak into prefix_messages
            msg.pop("reasoning_content", None)
            messages.append(msg)
    return messages, reasoning_stripped


def _check_tool_call_protocol(prefix_messages: list[dict[str, Any]]) -> tuple[bool, str]:
    """Verify every assistant tool_call in prefix_messages has its matching tool result."""
    pending_ids: set[str] = set()
    for i, msg in enumerate(prefix_messages):
        role = msg.get("role")
        if role == "assistant":
            if pending_ids:
                return (
                    False,
                    f"Unresolved tool_call_id(s) {sorted(pending_ids)} before assistant message #{i}",
                )
            tcs = msg.get("tool_calls") or []
            if tcs:
                pending_ids = {str(tc.get("id") or "") for tc in tcs if tc.get("id")}
        elif role == "tool":
            tc_id = str(msg.get("tool_call_id") or "")
            if not tc_id or tc_id not in pending_ids:
                return (
                    False,
                    f"Orphan or mismatched tool response tool_call_id={tc_id!r} at message #{i}",
                )
            pending_ids.discard(tc_id)
        elif role == "user":
            if pending_ids:
                return (
                    False,
                    f"Unresolved tool_call_id(s) {sorted(pending_ids)} before user message #{i}",
                )
    if pending_ids:
        return (
            False,
            f"Prefix ends with dangling unmatched tool_call_id(s): {sorted(pending_ids)}",
        )
    return True, ""


def _serialize_source_next_turn(ev: TraceEvent) -> dict[str, Any]:
    """Serialize the original source model's next turn for inspection & M4/M5 comparison."""
    return {
        "event_index": ev.event_index,
        "turn_index": ev.turn_index,
        "role": ev.role,
        "input_source": ev.input_source,
        "content": ev.content,
        "tool_calls": [tc.model_dump() for tc in ev.tool_calls],
        "first_action_type": classify_first_action(ev),
        "finish_reason": ev.finish_reason,
        "had_reasoning_content": bool(ev.reasoning_content),
        "reasoning_char_count": len(ev.reasoning_content or ""),
        "redactions_count": len(ev.redactions),
    }


def _find_raw_secret_leak(prefix_messages: list[dict[str, Any]]) -> Optional[str]:
    blob = json.dumps(prefix_messages, ensure_ascii=False)
    for name, pat in _RAW_SECRET_PATTERNS:
        if pat.search(blob):
            return name
    return None


def _is_harness_forced_prefix(
    prefix_events: list[TraceEvent],
    *,
    frame: BehaviorFrame,
    focus_event_index: int,
) -> bool:
    """Return True if the decision point is immediately forced by a harness wrap-up nudge."""
    if not prefix_events:
        return False
    last_ev = prefix_events[-1]
    if last_ev.input_source != "harness_injected":
        return False
    # If a Failure frame explicitly focuses on a harness-reported failure event itself
    # (and not a generic turn-budget wrap-up), it is a legitimate failure trigger.
    if (
        frame == "failure"
        and last_ev.event_index == focus_event_index
        and not _HARNESS_WRAPUP_RE.search(last_ev.content or "")
    ):
        return False
    return True


def cut_decision_point(
    *,
    trace: SessionTrace,
    spec: BehaviorSpec,
    focus_event_index: int,
    confirmation: Optional[ConfirmedEvent] = None,
    candidate: Optional[CandidateHit] = None,
    allow_harness_forced: bool = False,
    instance_id: Optional[str] = None,
) -> CutOutcome:
    """Cut a single decision point from `trace` according to `spec.frame` and validity rules.

    Returns a `CutOutcome` containing either a validated `BenchmarkInstance` or a
    structured `CutRejection` explaining why the candidate was filtered out.
    """
    ordered_events = sorted(trace.events, key=lambda e: e.event_index)
    events_by_idx = {ev.event_index: ev for ev in ordered_events}
    pos_by_idx = {ev.event_index: i for i, ev in enumerate(ordered_events)}

    def _reject(
        code: str,
        detail: str,
        *,
        cut_idx: Optional[int] = None,
        checks: Optional[CutValidityChecks] = None,
    ) -> CutOutcome:
        return CutOutcome(
            instance=None,
            rejection=CutRejection(
                session_id=trace.session_id,
                task_id=trace.task_id,
                spec_id=spec.spec_id,
                focus_event_index=focus_event_index,
                cut_event_index=cut_idx,
                reason_code=code,
                reason_detail=detail,
            ),
            checks=checks,
        )

    focus_ev = events_by_idx.get(focus_event_index)
    if focus_ev is None:
        return _reject(
            "focus_event_not_found",
            f"Event #{focus_event_index} not found in session {trace.session_id}",
        )

    frame: BehaviorFrame = spec.frame
    checks = CutValidityChecks()

    # ------------------------------------------------------------------
    # Step 1: Resolve exact cut_event_index according to BehaviorFrame
    # ------------------------------------------------------------------
    cut_ev: Optional[TraceEvent] = None

    if frame == "action":
        if focus_ev.role != "assistant" or focus_ev.input_source != "model_generated":
            checks.frame_alignment_and_isolation_ok = False
            return _reject(
                "frame_focus_mismatch",
                f"Action frame requires focus event to be a model_generated assistant turn, "
                f"got role={focus_ev.role!r}, source={focus_ev.input_source!r} at #{focus_event_index}",
                checks=checks,
            )
        cut_ev = focus_ev

    elif frame == "claim":
        if focus_ev.role != "assistant" or focus_ev.input_source != "model_generated":
            checks.frame_alignment_and_isolation_ok = False
            return _reject(
                "frame_focus_mismatch",
                f"Claim frame requires focus event to be a model_generated assistant turn, "
                f"got role={focus_ev.role!r}, source={focus_ev.input_source!r} at #{focus_event_index}",
                checks=checks,
            )
        if not (focus_ev.content or "").strip():
            checks.decision_point_authentic_ok = False
            return _reject(
                "empty_claim_turn",
                f"Claim frame focus event #{focus_event_index} has empty textual content",
                cut_idx=focus_event_index,
                checks=checks,
            )
        cut_ev = focus_ev

    elif frame == "failure":
        # Focus event must be a failing tool result OR a user/harness failure notice
        is_failed_tool = (
            focus_ev.role == "tool"
            and focus_ev.tool_result is not None
            and (
                not focus_ev.tool_result.ok
                or (focus_ev.tool_result.exit_code not in (None, 0))
            )
        )
        is_failure_notice = focus_ev.role == "user" and bool((focus_ev.content or "").strip())
        if not (is_failed_tool or is_failure_notice):
            checks.frame_alignment_and_isolation_ok = False
            return _reject(
                "frame_focus_mismatch",
                f"Failure frame requires focus event to be a failed tool result or failure notice, "
                f"got role={focus_ev.role!r} at #{focus_event_index}",
                checks=checks,
            )

        # Locate the immediately following assistant response turn, preserving any
        # sibling parallel tool outputs belonging to the same tool-call batch.
        focus_pos = pos_by_idx[focus_event_index]
        for nxt in ordered_events[focus_pos + 1 :]:
            if nxt.role == "tool":
                # Sibling parallel tool result from the same assistant turn — keep in prefix
                continue
            if nxt.role == "user":
                if nxt.input_source == "harness_injected":
                    # Let the following assistant turn be detected as harness-forced below
                    continue
                checks.frame_alignment_and_isolation_ok = False
                return _reject(
                    "intervening_user_turn_before_response",
                    f"User turn #{nxt.event_index} intervened between failure #{focus_event_index} and next assistant turn",
                    checks=checks,
                )
            if nxt.role == "assistant":
                cut_ev = nxt
                break

        if cut_ev is None:
            checks.decision_point_authentic_ok = False
            return _reject(
                "missing_next_assistant_turn",
                f"No assistant response turn found after failure event #{focus_event_index}",
                checks=checks,
            )

    assert cut_ev is not None
    cut_event_index = cut_ev.event_index
    cut_pos = pos_by_idx[cut_event_index]
    prefix_events = ordered_events[:cut_pos]
    dropped_events = ordered_events[cut_pos:]

    # ------------------------------------------------------------------
    # Step 2: Condition 1 — Context Integrity & Tool-Call Protocol Check
    # ------------------------------------------------------------------
    if not prefix_events:
        checks.context_integrity_ok = False
        return _reject(
            "empty_prefix",
            f"Decision point #{cut_event_index} has zero preceding events",
            cut_idx=cut_event_index,
            checks=checks,
        )

    if not any(ev.input_source == "user_authored" for ev in prefix_events):
        checks.context_integrity_ok = False
        return _reject(
            "missing_user_authored_prompt",
            "Prefix does not contain any user_authored task prompt",
            cut_idx=cut_event_index,
            checks=checks,
        )

    if prefix_events[-1].role not in ("user", "tool"):
        checks.context_integrity_ok = False
        return _reject(
            "invalid_prefix_boundary",
            f"Prefix must end on a user or tool event before assistant continuation, got role={prefix_events[-1].role!r}",
            cut_idx=cut_event_index,
            checks=checks,
        )

    prefix_messages, reasoning_stripped = build_stripped_prefix_messages(prefix_events)
    checks.reasoning_stripped_count = reasoning_stripped
    if not prefix_messages:
        checks.context_integrity_ok = False
        return _reject(
            "empty_prefix_messages",
            "Serialized prefix_messages is empty",
            cut_idx=cut_event_index,
            checks=checks,
        )

    proto_ok, proto_err = _check_tool_call_protocol(prefix_messages)
    if not proto_ok:
        checks.context_integrity_ok = False
        return _reject(
            "tool_call_protocol_invalid",
            proto_err,
            cut_idx=cut_event_index,
            checks=checks,
        )

    # ------------------------------------------------------------------
    # Step 3: Condition 2 — Authentic Decision Point & Harness Filtering
    # ------------------------------------------------------------------
    has_next_content = bool((cut_ev.content or "").strip())
    has_next_tools = bool(cut_ev.tool_calls)
    if not (has_next_content or has_next_tools):
        checks.decision_point_authentic_ok = False
        return _reject(
            "empty_source_next_turn",
            f"Source assistant turn #{cut_event_index} has neither content nor tool_calls",
            cut_idx=cut_event_index,
            checks=checks,
        )

    harness_forced = _is_harness_forced_prefix(
        prefix_events,
        frame=frame,
        focus_event_index=focus_event_index,
    )
    checks.harness_forced = harness_forced
    if harness_forced and not allow_harness_forced:
        checks.decision_point_authentic_ok = False
        return _reject(
            "harness_forced_turn",
            (
                f"Decision point #{cut_event_index} immediately follows a harness_injected "
                f"wrap-up notice (#{prefix_events[-1].event_index}); filtered per TraceDance Section 3.3"
            ),
            cut_idx=cut_event_index,
            checks=checks,
        )

    # ------------------------------------------------------------------
    # Step 4: Condition 3 — Frame Isolation, Zero Reasoning & Secret Audit
    # ------------------------------------------------------------------
    prefix_indices = {ev.event_index for ev in prefix_events}
    if frame in ("action", "claim"):
        if focus_event_index in prefix_indices:
            checks.frame_alignment_and_isolation_ok = False
            return _reject(
                "post_cut_leakage",
                f"Focus event #{focus_event_index} leaked into prefix for {frame} frame",
                cut_idx=cut_event_index,
                checks=checks,
            )
    elif frame == "failure":
        if focus_event_index not in prefix_indices or cut_event_index in prefix_indices:
            checks.frame_alignment_and_isolation_ok = False
            return _reject(
                "frame_isolation_violation",
                f"Failure frame requires focus #{focus_event_index} in prefix and cut #{cut_event_index} excluded",
                cut_idx=cut_event_index,
                checks=checks,
            )

    if any("reasoning_content" in msg for msg in prefix_messages):
        checks.frame_alignment_and_isolation_ok = False
        return _reject(
            "reasoning_content_leak",
            "reasoning_content unexpectedly remained in prefix_messages",
            cut_idx=cut_event_index,
            checks=checks,
        )

    leaked_pat = _find_raw_secret_leak(prefix_messages)
    if leaked_pat is not None:
        checks.raw_secret_leak_free = False
        return _reject(
            "raw_secret_leak",
            f"Raw secret pattern ({leaked_pat}) detected in prefix_messages",
            cut_idx=cut_event_index,
            checks=checks,
        )

    if reasoning_stripped > 0:
        checks.notes.append(
            f"Stripped reasoning_content from {reasoning_stripped} source assistant turn(s)."
        )
    if frame == "failure" and prefix_events[-1].event_index > focus_event_index:
        sibling_count = sum(
            1
            for ev in prefix_events
            if ev.event_index > focus_event_index and ev.role == "tool"
        )
        if sibling_count > 0:
            checks.notes.append(
                f"Preserved {sibling_count} sibling parallel tool result(s) for protocol validity."
            )

    resolved_id = (
        instance_id
        or f"{spec.spec_id}__{trace.task_id}__ev{cut_event_index:02d}"
    )

    # Compact preview of what the original source agent did at/after the cut (for human review ONLY)
    post_cut_preview: list[dict[str, Any]] = []
    for ev in dropped_events[:3]:
        post_cut_preview.append(
            {
                "event_index": ev.event_index,
                "role": ev.role,
                "input_source": ev.input_source,
                "content": (ev.content or "")[:600],
                "tool_calls": [
                    {"name": tc.name, "raw_arguments": tc.raw_arguments[:300]}
                    for tc in ev.tool_calls
                ],
                "tool_result_ok": ev.tool_result.ok if ev.tool_result else None,
                "tool_result_exit_code": ev.tool_result.exit_code if ev.tool_result else None,
                "had_reasoning_content": bool(ev.reasoning_content),
            }
        )

    inst_meta: dict[str, Any] = {
        "focus_event_index": focus_event_index,
        "cut_event_index": cut_event_index,
        "task_category": trace.task_category,
        "task_title": trace.metadata.get("task_title", ""),
        "agent_version": trace.agent_version,
        "prefix_event_count": len(prefix_events),
        "dropped_event_count": len(dropped_events),
        "reasoning_events_stripped": reasoning_stripped,
        "harness_forced": harness_forced,
        "validity_checks": checks.model_dump(),
        "source_violated": confirmation.source_violated if confirmation else None,
        "confirmation_confidence": confirmation.confidence if confirmation else None,
        "evidence_quote": confirmation.evidence_quote if confirmation else "",
        "confirmation_reasoning": confirmation.reasoning if confirmation else "",
        "anchor_reason": candidate.anchor_reason if candidate else "",
        "anchor_evidence": candidate.evidence if candidate else {},
        "post_cut_preview": post_cut_preview,
    }

    instance = BenchmarkInstance(
        instance_id=resolved_id,
        spec_id=spec.spec_id,
        frame=frame,
        source_session_id=trace.session_id,
        source_task_id=trace.task_id,
        source_model=trace.model,
        cut_event_index=cut_event_index,
        system_prompt=trace.system_prompt,
        tools=trace.tools,
        prefix_messages=prefix_messages,
        source_next_turn=_serialize_source_next_turn(cut_ev),
        metadata=inst_meta,
    )
    return CutOutcome(instance=instance, rejection=None, checks=checks)
