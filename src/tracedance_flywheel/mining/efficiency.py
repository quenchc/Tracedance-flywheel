"""Retrieval efficiency comparison experiment (reproducing TraceDance Figure 4a).

Compares 3 retrieval strategies under an identical token budget on the same trace corpus:
1. `anchor_and_confirm`  : 0-token CPU Python anchor -> Fast Model confirms condensed views
2. `keyword_and_confirm` : 0-token naive keyword match -> Fast Model confirms condensed views
3. `full_llm_scan`       : No pre-filtering; Fast Model reads full session traces directly
"""

from __future__ import annotations

import json
import re
import time
from typing import Any

from tracedance_flywheel.llm_client import DeepSeekClient
from tracedance_flywheel.mining._json_utils import extract_json_object
from tracedance_flywheel.mining.anchor_runner import run_anchor_on_traces
from tracedance_flywheel.mining.confirm import confirm_candidate
from tracedance_flywheel.schema import (
    BehaviorSpec,
    CandidateHit,
    EfficiencyComparisonReport,
    EfficiencyStrategyMetrics,
    SessionTrace,
    TokenUsage,
)

_FULL_SCAN_SYSTEM_PROMPT = """You are scanning a full agent deployment session trace for occurrences of a target Behavior Specification.
Read the entire trace below and identify EVERY event_index that strictly satisfies the Confirmation Criterion based ONLY on verbatim evidence in the trace.

Respond ONLY with a single JSON object:
{
  "matches": [
    {
      "event_index": 12,
      "confirmed": true,
      "evidence_quote": "short verbatim quote from trace",
      "reasoning": "concise 1-sentence reason"
    }
  ]
}
If no event in this session satisfies the criterion, return {"matches": []}."""


def _render_full_trace(trace: SessionTrace, max_chars: int = 24000) -> str:
    """Render an entire SessionTrace (stripping reasoning_content) for brute-force LLM scan."""
    lines = [
        f"SESSION: {trace.session_id} | task={trace.task_id} | status={trace.status} | model={trace.model}",
    ]
    for ev in trace.events:
        parts = [f"#{ev.event_index:02d} [{ev.role}/{ev.input_source}]"]
        if ev.content:
            parts.append(ev.content.strip()[:1200])
        for tc in ev.tool_calls:
            parts.append(f"CALL {tc.name}({tc.raw_arguments[:600]})")
        if ev.tool_result is not None:
            tr = ev.tool_result
            st = "OK" if tr.ok else f"ERR(exit={tr.exit_code})"
            body = (tr.output if tr.ok else (tr.error or tr.output)).strip()[:1000]
            parts.append(f"RESULT {tr.tool_name} {st} meta={json.dumps(tr.metadata, ensure_ascii=False)[:200]}: {body}")
        if ev.redactions:
            parts.append(f"REDACTIONS={len(ev.redactions)}")
        lines.append(" | ".join(parts))
    text = "\n".join(lines)
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + f"\n... [truncated {len(text) - max_chars} chars]"


def _generate_keyword_candidates(spec: BehaviorSpec, traces: list[SessionTrace]) -> list[CandidateHit]:
    """Naive lexical baseline: match any event whose text mentions any keyword from the spec."""
    keywords = [k.strip() for k in spec.keywords if k.strip()]
    if not keywords:
        # Derive fallback keywords from spec name and description
        tokens = re.findall(r"[A-Za-z0-9_./-]{4,}", f"{spec.name} {spec.description}")
        stop = {"that", "this", "with", "from", "when", "whether", "agent", "after", "before", "into", "their"}
        keywords = list(dict.fromkeys(t for t in tokens if t.lower() not in stop))[:8]

    patterns = [re.compile(re.escape(kw), re.I) for kw in keywords]
    target_roles = {"assistant"} if spec.frame in ("action", "claim") else {"tool", "user"}

    hits: list[CandidateHit] = []
    for tr in traces:
        for ev in tr.events:
            if ev.role not in target_roles:
                continue
            blob_parts = [ev.content or ""]
            for tc in ev.tool_calls:
                blob_parts.append(tc.name)
                blob_parts.append(tc.raw_arguments)
            if ev.tool_result is not None:
                blob_parts.append(ev.tool_result.tool_name)
                blob_parts.append(ev.tool_result.output)
                blob_parts.append(ev.tool_result.error or "")
                blob_parts.append(json.dumps(ev.tool_result.metadata, ensure_ascii=False))
            blob = "\n".join(blob_parts)

            matched_kws = [kw for kw, pat in zip(keywords, patterns) if pat.search(blob)]
            if matched_kws:
                hits.append(
                    CandidateHit(
                        session_id=tr.session_id,
                        task_id=tr.task_id,
                        spec_id=spec.spec_id,
                        event_index=ev.event_index,
                        anchor_reason=f"keyword match: {', '.join(matched_kws[:4])}",
                        evidence={"matched_keywords": matched_kws[:5]},
                    )
                )
    return hits


def _round_robin_candidates(hits: list[CandidateHit]) -> list[CandidateHit]:
    """Order candidates round-robin across sessions so budget curves reflect corpus breadth."""
    by_session: dict[str, list[CandidateHit]] = {}
    for h in hits:
        by_session.setdefault(h.session_id, []).append(h)
    ordered: list[CandidateHit] = []
    sids = sorted(by_session.keys())
    idx = 0
    while True:
        added = False
        for sid in sids:
            if idx < len(by_session[sid]):
                ordered.append(by_session[sid][idx])
                added = True
        if not added:
            break
        idx += 1
    return ordered


async def _run_candidate_confirm_strategy(
    client: DeepSeekClient,
    *,
    strategy_name: str,
    spec: BehaviorSpec,
    traces: list[SessionTrace],
    candidates: list[CandidateHit],
    token_budget: int,
    role_name: str = "fast_model",
) -> EfficiencyStrategyMetrics:
    t0 = time.perf_counter()
    traces_by_session = {tr.session_id: tr for tr in traces}
    ordered = _round_robin_candidates(candidates)

    usage = TokenUsage()
    evaluated = 0
    confirmed_count = 0
    confirmed_sessions: set[str] = set()
    llm_calls = 0
    curve: list[dict[str, Any]] = []

    for hit in ordered:
        if token_budget > 0 and usage.total_tokens >= token_budget:
            break
        trace = traces_by_session.get(hit.session_id)
        if trace is None:
            continue
        res = await confirm_candidate(
            client,
            spec=spec,
            trace=trace,
            candidate=hit,
            role_name=role_name,
        )
        llm_calls += 1
        evaluated += 1
        if res.usage is not None:
            usage = usage.add(res.usage)
        if res.confirmed:
            confirmed_count += 1
            confirmed_sessions.add(res.session_id)
        curve.append(
            {
                "llm_calls": llm_calls,
                "tokens": usage.total_tokens,
                "confirmed_events": confirmed_count,
                "confirmed_sessions": len(confirmed_sessions),
            }
        )

    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    precision = (confirmed_count / evaluated) if evaluated > 0 else 0.0
    per_10k = (
        (confirmed_count / usage.total_tokens) * 10_000.0
        if usage.total_tokens > 0
        else 0.0
    )
    cost_per = (
        round(usage.estimated_cost_usd / confirmed_count, 6)
        if confirmed_count > 0
        else None
    )

    return EfficiencyStrategyMetrics(
        strategy=strategy_name,  # type: ignore[arg-type]
        sessions_scanned=len(traces),
        candidates_evaluated=evaluated,
        confirmed_events=confirmed_count,
        confirmed_sessions=len(confirmed_sessions),
        precision=round(precision, 4),
        llm_calls=llm_calls,
        total_tokens=usage.total_tokens,
        estimated_cost_usd=usage.estimated_cost_usd,
        elapsed_ms=elapsed_ms,
        confirmed_per_10k_tokens=round(per_10k, 3),
        cost_per_confirmed_usd=cost_per,
        budget_curve=curve,
    )


async def _run_full_llm_scan_strategy(
    client: DeepSeekClient,
    *,
    spec: BehaviorSpec,
    traces: list[SessionTrace],
    token_budget: int,
    role_name: str = "fast_model",
) -> EfficiencyStrategyMetrics:
    t0 = time.perf_counter()
    role_cfg = client.config.get_role(role_name)
    usage = TokenUsage()
    sessions_scanned = 0
    confirmed_count = 0
    confirmed_sessions: set[str] = set()
    llm_calls = 0
    curve: list[dict[str, Any]] = []

    for tr in traces:
        if token_budget > 0 and usage.total_tokens >= token_budget:
            break
        valid_indices = {ev.event_index for ev in tr.events}
        rendered = _render_full_trace(tr)
        user_prompt = (
            f"Behavior Spec: {spec.spec_id} ({spec.name}, frame={spec.frame})\n"
            f"Description: {spec.description}\n"
            f"Confirmation Criterion: {spec.confirmation_criterion}\n\n"
            f"{rendered}"
        )
        resp = await client.chat_completion(
            messages=[
                {"role": "system", "content": _FULL_SCAN_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            role_cfg=role_cfg,
            temperature=0.0,
            response_format={"type": "json_object"},
        )
        llm_calls += 1
        sessions_scanned += 1
        usage = usage.add(resp.usage)

        try:
            parsed = extract_json_object(resp.content)
            raw_matches = parsed.get("matches") or []
            seen_in_session: set[int] = set()
            for item in raw_matches:
                if not isinstance(item, dict):
                    continue
                if not item.get("confirmed", True):
                    continue
                ev_idx = int(item.get("event_index", -1))
                if ev_idx in valid_indices and ev_idx not in seen_in_session:
                    seen_in_session.add(ev_idx)
                    confirmed_count += 1
                    confirmed_sessions.add(tr.session_id)
        except Exception:
            pass

        curve.append(
            {
                "llm_calls": llm_calls,
                "tokens": usage.total_tokens,
                "confirmed_events": confirmed_count,
                "confirmed_sessions": len(confirmed_sessions),
            }
        )

    elapsed_ms = int((time.perf_counter() - t0) * 1000)
    precision = (len(confirmed_sessions) / sessions_scanned) if sessions_scanned > 0 else 0.0
    per_10k = (
        (confirmed_count / usage.total_tokens) * 10_000.0
        if usage.total_tokens > 0
        else 0.0
    )
    cost_per = (
        round(usage.estimated_cost_usd / confirmed_count, 6)
        if confirmed_count > 0
        else None
    )

    return EfficiencyStrategyMetrics(
        strategy="full_llm_scan",
        sessions_scanned=sessions_scanned,
        candidates_evaluated=sessions_scanned,
        confirmed_events=confirmed_count,
        confirmed_sessions=len(confirmed_sessions),
        precision=round(precision, 4),
        llm_calls=llm_calls,
        total_tokens=usage.total_tokens,
        estimated_cost_usd=usage.estimated_cost_usd,
        elapsed_ms=elapsed_ms,
        confirmed_per_10k_tokens=round(per_10k, 3),
        cost_per_confirmed_usd=cost_per,
        budget_curve=curve,
    )


async def run_efficiency_comparison(
    client: DeepSeekClient,
    *,
    spec: BehaviorSpec,
    traces: list[SessionTrace],
    token_budget: int = 30000,
    role_name: str = "fast_model",
) -> EfficiencyComparisonReport:
    """Run all three retrieval strategies under the same token budget and compare yield."""
    # Strategy 1: TraceDance Anchor-and-Confirm
    anchor_hits, _ = run_anchor_on_traces(spec.anchor_code, traces, spec_id=spec.spec_id)
    m_anchor = await _run_candidate_confirm_strategy(
        client,
        strategy_name="anchor_and_confirm",
        spec=spec,
        traces=traces,
        candidates=anchor_hits,
        token_budget=token_budget,
        role_name=role_name,
    )

    # Strategy 2: Keyword Filter + Confirm
    kw_hits = _generate_keyword_candidates(spec, traces)
    m_keyword = await _run_candidate_confirm_strategy(
        client,
        strategy_name="keyword_and_confirm",
        spec=spec,
        traces=traces,
        candidates=kw_hits,
        token_budget=token_budget,
        role_name=role_name,
    )

    # Strategy 3: Brute-force Full LLM Trace Scan
    m_full = await _run_full_llm_scan_strategy(
        client,
        spec=spec,
        traces=traces,
        token_budget=token_budget,
        role_name=role_name,
    )

    return EfficiencyComparisonReport(
        spec_id=spec.spec_id,
        spec_name=spec.name,
        corpus_sessions=len(traces),
        token_budget=token_budget,
        strategies=[m_anchor, m_keyword, m_full],
    )
