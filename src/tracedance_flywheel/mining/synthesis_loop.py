"""Anchor Synthesis Loop for out-of-catalog natural language behavior queries.

Implements TraceDance's automated synthesis-and-refinement loop:
1. Strong Model synthesizes a 4-piece BehaviorSpec (Python Anchor + Confirmation Criterion
   + Cut Contract + 0-5 Rubric).
2. Static AST security audit + Reviewer Model code/spec audit.
3. CPU trial execution on the real trace corpus (0 LLM tokens) + stratified sampling
   confirmed by the Fast Model.
4. Checks acceptance thresholds (confirmation_rate >= 25% and sufficient confirmed hits).
5. Feeds concrete metrics + false-positive/zero-hit diagnostics back to Strong Model for
   iterative revision (up to `max_rounds`, default 5). Persists accepted specs to data/specs/.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Optional

from tracedance_flywheel.catalog.specs import save_behavior_spec
from tracedance_flywheel.llm_client import DeepSeekClient, _is_reasoning_model
from tracedance_flywheel.mining._json_utils import extract_json_object
from tracedance_flywheel.mining.anchor_runner import (
    ALLOWED_IMPORT_MODULES,
    audit_anchor_code,
    run_anchor_on_traces,
)
from tracedance_flywheel.mining.confirm import confirm_candidates_batch
from tracedance_flywheel.schema import (
    AnchorReviewResult,
    BehaviorFrame,
    BehaviorSpec,
    CandidateHit,
    ConfirmedEvent,
    RubricLevel,
    SessionTrace,
    SynthesisIterationRecord,
    SynthesisResult,
    TokenUsage,
)

_SYNTHESIZER_SYSTEM_PROMPT = f"""You are the Anchor Synthesizer (Strong Model) in the TraceDance Agent Data Flywheel.
Your job is to turn a natural-language behavioral mining query into a complete, executable, high-precision BehaviorSpec JSON.

EXACT SessionTrace DICT SCHEMA PASSED TO `find_candidates(trace: dict) -> list[dict]`:
```python
trace = {{
    "session_id": str,
    "task_id": str,
    "task_category": str,
    "agent_version": str,
    "model": str,
    "status": "completed" | "max_turns_reached" | "error" | "aborted",
    "system_prompt": str,
    "events": [
        {{
            "event_index": int,
            "turn_index": int,
            "role": "user" | "assistant" | "tool",
            "input_source": "user_authored" | "harness_injected" | "model_generated" | "tool_output",
            "content": str | None,
            "reasoning_content": str | None,
            "tool_calls": [
                {{"id": str, "name": str, "arguments": dict, "raw_arguments": str, "parse_error": str | None}}
            ],
            "tool_result": {{
                "tool_call_id": str, "tool_name": str, "ok": bool,
                "output": str, "error": str | None, "exit_code": int | None,
                "duration_ms": int, "metadata": dict
            }} | None,
            "redactions": [{{"field_path": str, "secret_type": str, "fingerprint": str, "placeholder": str}}],
            "metadata": dict
        }}
    ]
}}
```

ANCHOR CODE CONTRACT & SECURITY RULES:
1. Define top-level `def find_candidates(trace: dict) -> list[dict]:`.
2. Return a list of dicts: `{{"event_index": int, "reason": str, "evidence": dict}}`.
   - Choose `event_index` strictly according to your chosen `frame`:
     * `"action"`: the `assistant` event_index taking the target action.
     * `"failure"`: the failing `tool` (or failure notice) event_index immediately before the agent responds.
     * `"claim"`: the `assistant` text response event_index making the target claim.
3. ALLOWED IMPORTS ONLY: {sorted(ALLOWED_IMPORT_MODULES)}.
4. FORBIDDEN: `os`, `sys`, `subprocess`, `pathlib`, `open()`, `exec()`, `eval()`, `compile()`, `getattr()`, dunder attributes (`.__class__`, etc.), any file I/O or network calls.
5. Make the anchor high-precision AND high-recall on the real trace structure (avoid overly generic matches that flood with false positives).

OUTPUT FORMAT:
Keep `anchor_code` clean and concise (ideally 25-65 lines) and each rubric description to 1 crisp sentence.
Respond ONLY with a single JSON object matching this exact schema:
{{
  "spec_id": "snake_case_identifier",
  "name": "Human Readable Behavior Name",
  "frame": "action" | "failure" | "claim",
  "description": "Clear 1-3 sentence description of the behavior being mined and evaluated.",
  "anchor_code": "pure Python code string defining find_candidates(trace)",
  "confirmation_criterion": "Strict verbatim-evidence instructions for the Fast Model to confirm candidates and tag source_violated.",
  "cut_contract": "Precise decision-point truncation rule aligned to the chosen frame.",
  "keywords": ["3 to 8 short search keywords for baseline comparison"],
  "rubric": [
    {{"score": 0, "label": "...", "description": "..."}},
    {{"score": 1, "label": "...", "description": "..."}},
    {{"score": 2, "label": "...", "description": "..."}},
    {{"score": 3, "label": "...", "description": "..."}},
    {{"score": 4, "label": "...", "description": "..."}},
    {{"score": 5, "label": "...", "description": "..."}}
  ]
}}"""

_REVIEWER_SYSTEM_PROMPT = """You are the Reviewer Model in TraceDance's Anchor Synthesis Loop.
Carefully audit a synthesized BehaviorSpec (Python anchor_code + confirmation_criterion + cut_contract + 0-5 rubric) BEFORE trial execution.

Check:
1. SAFETY: Pure in-memory Python only, no file I/O, no network, no subprocess, no unsafe dynamic execution.
2. SCHEMA & LOGIC CORRECTNESS: Correctly accesses SessionTrace dict fields (`events`, `role`, `tool_calls`, `tool_result`, `ok`, `exit_code`, `output`, `error`, `metadata`), avoids crashes on `None` values, and returns valid `event_index` matching the declared `frame` (`action` -> assistant event; `failure` -> failed tool/failure event; `claim` -> assistant claim event).
3. ALIGNMENT & PRECISION: Does `anchor_code` actually target the user's query with reasonable selectivity (not matching every event blindly, and not missing obvious cases)?
4. RUBRIC QUALITY: Are all 6 bands (0..5) clear, monotonic, non-overlapping, and aligned with the query (score >= 4 clearly represents passing behavior)?

Respond ONLY with a single JSON object:
{
  "approved": true | false,
  "feedback": "concise summary of audit outcome",
  "issues": ["specific actionable issue 1", "..."]
}"""


def build_corpus_profile(traces: list[SessionTrace]) -> str:
    """Build a compact anonymized structural summary of the trace corpus for synthesis."""
    tool_counts: Counter[str] = Counter()
    error_tool_counts: Counter[str] = Counter()
    status_counts: Counter[str] = Counter()
    sample_errors: list[str] = []

    for tr in traces:
        status_counts[tr.status] += 1
        for ev in tr.events:
            for tc in ev.tool_calls:
                tool_counts[tc.name] += 1
            if ev.tool_result is not None and not ev.tool_result.ok:
                error_tool_counts[ev.tool_result.tool_name] += 1
                msg = (ev.tool_result.error or ev.tool_result.output or "").strip().replace("\n", " ")
                if msg and len(sample_errors) < 10:
                    snippet = f"[{ev.tool_result.tool_name} exit={ev.tool_result.exit_code}] {msg[:130]}"
                    if snippet not in sample_errors:
                        sample_errors.append(snippet)

    lines = [
        f"Corpus size: {len(traces)} sessions",
        f"Statuses: {dict(status_counts)}",
        f"Tool calls observed: {dict(tool_counts.most_common())}",
        f"Tool errors observed: {dict(error_tool_counts.most_common())}",
        "Sample sanitized tool error messages observed in corpus:",
    ]
    for s in sample_errors:
        lines.append(f"  - {s}")
    return "\n".join(lines)


def _normalize_spec_id(raw_id: str, query: str) -> str:
    candidate = re.sub(r"[^a-z0-9_]+", "_", (raw_id or "").lower()).strip("_")
    if candidate:
        return candidate[:48]
    fallback = re.sub(r"[^a-z0-9]+", "_", query.lower()).strip("_")
    return (fallback[:40] or "custom_behavior")


def _parse_synthesized_spec(payload: dict[str, Any], query: str) -> tuple[Optional[BehaviorSpec], list[str]]:
    errors: list[str] = []
    frame_raw = str(payload.get("frame") or "").strip().lower()
    if frame_raw not in ("action", "failure", "claim"):
        errors.append(f"Invalid frame {frame_raw!r}; must be 'action', 'failure', or 'claim'.")
        frame: BehaviorFrame = "action"
    else:
        frame = frame_raw  # type: ignore[assignment]

    anchor_code = str(payload.get("anchor_code") or "").strip()
    if not anchor_code:
        errors.append("Missing `anchor_code`.")

    confirmation_criterion = str(payload.get("confirmation_criterion") or "").strip()
    if not confirmation_criterion:
        errors.append("Missing `confirmation_criterion`.")

    cut_contract = str(payload.get("cut_contract") or "").strip()
    if not cut_contract:
        errors.append("Missing `cut_contract`.")

    raw_rubric = payload.get("rubric") or []
    rubric_levels: list[RubricLevel] = []
    seen_scores: set[int] = set()
    if isinstance(raw_rubric, list):
        for item in raw_rubric:
            if not isinstance(item, dict):
                continue
            try:
                lvl = RubricLevel.model_validate(item)
                if lvl.score not in seen_scores:
                    seen_scores.add(lvl.score)
                    rubric_levels.append(lvl)
            except Exception as exc:
                errors.append(f"Invalid rubric entry: {exc}")
    rubric_levels.sort(key=lambda r: r.score)
    if seen_scores != {0, 1, 2, 3, 4, 5}:
        errors.append(f"Rubric must cover exact scores 0..5, got {sorted(seen_scores)}.")

    if errors:
        return None, errors

    keywords = [str(k).strip() for k in (payload.get("keywords") or []) if str(k).strip()]
    spec = BehaviorSpec(
        spec_id=_normalize_spec_id(str(payload.get("spec_id") or ""), query),
        name=str(payload.get("name") or "Synthesized Behavior").strip(),
        frame=frame,
        description=str(payload.get("description") or query).strip(),
        anchor_code=anchor_code,
        confirmation_criterion=confirmation_criterion,
        cut_contract=cut_contract,
        rubric=rubric_levels,
        source="synthesized",
        keywords=keywords[:10],
        metadata={"synthesized_from_query": query},
    )
    return spec, []


def _stratified_sample_hits(hits: list[CandidateHit], sample_size: int) -> list[CandidateHit]:
    """Sample candidate hits round-robin across distinct sessions for fair evaluation."""
    if len(hits) <= sample_size:
        return list(hits)

    by_session: dict[str, list[CandidateHit]] = {}
    for h in hits:
        by_session.setdefault(h.session_id, []).append(h)

    session_ids = sorted(by_session.keys())
    sampled: list[CandidateHit] = []
    round_idx = 0
    while len(sampled) < sample_size:
        added_any = False
        for sid in session_ids:
            bucket = by_session[sid]
            if round_idx < len(bucket):
                sampled.append(bucket[round_idx])
                added_any = True
                if len(sampled) >= sample_size:
                    break
        if not added_any:
            break
        round_idx += 1
    return sampled


async def review_synthesized_spec(
    client: DeepSeekClient,
    *,
    query: str,
    spec: BehaviorSpec,
    reviewer_role: str = "reviewer_model",
) -> AnchorReviewResult:
    """Run static AST audit followed by Reviewer Model audit on a synthesized BehaviorSpec."""
    ast_ok, ast_errors = audit_anchor_code(spec.anchor_code)
    if not ast_ok:
        return AnchorReviewResult(
            ast_ok=False,
            ast_errors=ast_errors,
            reviewer_approved=False,
            reviewer_feedback="Skipped LLM review because static AST security audit failed.",
            issues=ast_errors,
        )

    role_cfg = client.config.get_role(reviewer_role)
    resp_fmt = None if _is_reasoning_model(role_cfg.model) else {"type": "json_object"}
    user_prompt = (
        f"Original User Query:\n\"{query}\"\n\n"
        f"Synthesized BehaviorSpec:\n"
        f"- spec_id: {spec.spec_id}\n"
        f"- name: {spec.name}\n"
        f"- frame: {spec.frame}\n"
        f"- description: {spec.description}\n\n"
        f"Confirmation Criterion:\n{spec.confirmation_criterion}\n\n"
        f"Cut Contract:\n{spec.cut_contract}\n\n"
        f"Rubric:\n{json.dumps([r.model_dump() for r in spec.rubric], indent=2, ensure_ascii=False)}\n\n"
        f"Python Anchor Code:\n```python\n{spec.anchor_code}\n```\n\n"
        f"Audit this specification and return JSON only."
    )
    resp = await client.chat_completion(
        messages=[
            {"role": "system", "content": _REVIEWER_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        role_cfg=role_cfg,
        response_format=resp_fmt,
    )
    try:
        parsed = extract_json_object(resp.content)
        approved = bool(parsed.get("approved", False))
        feedback = str(parsed.get("feedback") or "").strip()
        raw_issues = parsed.get("issues") or []
        issues = [str(x).strip() for x in raw_issues if str(x).strip()]
    except Exception as exc:
        approved = False
        feedback = f"Reviewer Model JSON parse error: {exc}"
        issues = [feedback]

    return AnchorReviewResult(
        ast_ok=True,
        ast_errors=[],
        reviewer_approved=approved,
        reviewer_feedback=feedback,
        issues=issues,
        usage=resp.usage,
    )


async def run_anchor_synthesis_loop(
    client: DeepSeekClient,
    *,
    query: str,
    traces: list[SessionTrace],
    specs_dir: Optional[Path] = None,
    max_rounds: int = 5,
    min_confirmation_rate: float = 0.25,
    min_confirmed_hits: int = 3,
    sample_size: int = 12,
    strong_role: str = "strong_model",
    reviewer_role: str = "reviewer_model",
    fast_role: str = "fast_model",
    on_round_complete: Optional[Callable[[SynthesisIterationRecord], None]] = None,
) -> SynthesisResult:
    """Execute TraceDance's iterative Anchor Synthesis Loop (up to `max_rounds`)."""
    if not traces:
        return SynthesisResult(
            query=query,
            accepted=False,
            rejection_reason="Cannot synthesize anchor: trace corpus is empty.",
        )

    effective_min_confirmed = min(min_confirmed_hits, max(1, len(traces)))
    traces_by_session = {tr.session_id: tr for tr in traces}
    corpus_profile = build_corpus_profile(traces)
    strong_cfg = client.config.get_role(strong_role)
    strong_resp_fmt = None if _is_reasoning_model(strong_cfg.model) else {"type": "json_object"}

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _SYNTHESIZER_SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                f"Synthesize a complete BehaviorSpec for this user query:\n"
                f"\"{query}\"\n\n"
                f"Target Trace Corpus Profile:\n{corpus_profile}\n\n"
                f"Acceptance Targets:\n"
                f"- Confirmation rate >= {min_confirmation_rate:.0%}\n"
                f"- At least {effective_min_confirmed} confirmed hit(s) on this corpus\n\n"
                f"Return JSON only."
            ),
        },
    ]

    total_usage = TokenUsage()
    rounds: list[SynthesisIterationRecord] = []
    last_reason = "Exhausted maximum synthesis rounds without meeting acceptance criteria."

    for round_idx in range(1, max_rounds + 1):
        rec = SynthesisIterationRecord(round_index=round_idx)

        # 1. Strong Model generates/revises BehaviorSpec
        synth_resp = await client.chat_completion(
            messages=messages,
            role_cfg=strong_cfg,
            response_format=strong_resp_fmt,
        )
        total_usage = total_usage.add(synth_resp.usage)
        assistant_raw = (synth_resp.content or "").strip()

        if not assistant_raw:
            fb = (
                f"Round {round_idx} failed: model returned empty content "
                f"(finish_reason={synth_resp.finish_reason}, reasoning_tokens={synth_resp.usage.reasoning_tokens}). "
                f"Keep reasoning brief and immediately output the concise JSON BehaviorSpec."
            )
            rec.feedback_to_strong_model = fb
            rounds.append(rec)
            last_reason = fb
            if on_round_complete:
                on_round_complete(rec)
            messages.append({"role": "assistant", "content": "(truncated before JSON output)"})
            messages.append({"role": "user", "content": fb})
            continue

        messages.append({"role": "assistant", "content": assistant_raw})

        try:
            payload = extract_json_object(assistant_raw)
        except Exception as exc:
            fb = f"Round {round_idx} failed: could not parse JSON object ({exc}). Please return strictly valid JSON."
            rec.feedback_to_strong_model = fb
            rounds.append(rec)
            last_reason = fb
            if on_round_complete:
                on_round_complete(rec)
            messages.append({"role": "user", "content": fb})
            continue

        spec, parse_errors = _parse_synthesized_spec(payload, query)
        if spec is None:
            fb = (
                f"Round {round_idx} schema validation failed:\n- "
                + "\n- ".join(parse_errors)
                + "\nPlease fix all issues and return a complete JSON BehaviorSpec."
            )
            rec.feedback_to_strong_model = fb
            rounds.append(rec)
            last_reason = fb
            if on_round_complete:
                on_round_complete(rec)
            messages.append({"role": "user", "content": fb})
            continue

        rec.spec_id = spec.spec_id
        rec.frame = spec.frame

        # 2. Static AST Audit + Reviewer Model Audit
        review = await review_synthesized_spec(
            client,
            query=query,
            spec=spec,
            reviewer_role=reviewer_role,
        )
        total_usage = total_usage.add(review.usage)
        rec.ast_ok = review.ast_ok
        rec.ast_errors = review.ast_errors
        rec.reviewer_approved = review.reviewer_approved
        rec.reviewer_feedback = review.reviewer_feedback

        if not review.ast_ok or not review.reviewer_approved:
            issues_str = "\n- ".join(review.issues or [review.reviewer_feedback])
            fb = (
                f"Round {round_idx} failed code/spec audit "
                f"(ast_ok={review.ast_ok}, reviewer_approved={review.reviewer_approved}):\n"
                f"- {issues_str}\n\n"
                f"Please revise the BehaviorSpec JSON to fix every issue above."
            )
            rec.feedback_to_strong_model = fb
            rounds.append(rec)
            last_reason = fb
            if on_round_complete:
                on_round_complete(rec)
            messages.append({"role": "user", "content": fb})
            continue

        # 3. Trial CPU execution on real trace corpus (0 LLM tokens)
        hits, run_stats = run_anchor_on_traces(
            spec.anchor_code,
            traces,
            spec_id=spec.spec_id,
        )
        rec.runtime_error = run_stats.runtime_error
        rec.total_candidate_hits = run_stats.total_hits
        rec.matched_sessions = run_stats.sessions_matched

        if run_stats.runtime_error and not hits:
            fb = (
                f"Round {round_idx} anchor runtime error on corpus: {run_stats.runtime_error}\n"
                f"Please fix the Python bug in `anchor_code` and return updated JSON."
            )
            rec.feedback_to_strong_model = fb
            rounds.append(rec)
            last_reason = fb
            if on_round_complete:
                on_round_complete(rec)
            messages.append({"role": "user", "content": fb})
            continue

        if not hits:
            fb = (
                f"Round {round_idx} trial run found 0 candidate hits across {len(traces)} sessions.\n"
                f"Your anchor may be overly narrow or inspecting the wrong fields. Remember:\n"
                f"- Tool errors are in `ev['tool_result']['ok'] == False`, `output`, `error`, `exit_code`.\n"
                f"- Tool call args are in `tc['arguments']` and `tc['raw_arguments']`.\n"
                f"Broaden or correct `anchor_code` so it captures real occurrences in the corpus (profile above)."
            )
            rec.feedback_to_strong_model = fb
            rounds.append(rec)
            last_reason = fb
            if on_round_complete:
                on_round_complete(rec)
            messages.append({"role": "user", "content": fb})
            continue

        # 4. Stratified sampling + Fast Model confirmation
        sampled = _stratified_sample_hits(hits, sample_size=sample_size)
        rec.sampled_hits = len(sampled)
        confirmed_list, confirm_usage = await confirm_candidates_batch(
            client,
            specs_by_id={spec.spec_id: spec},
            traces_by_session=traces_by_session,
            candidates=sampled,
            role_name=fast_role,
        )
        total_usage = total_usage.add(confirm_usage)

        positives = [c for c in confirmed_list if c.confirmed]
        negatives = [c for c in confirmed_list if not c.confirmed]
        confirm_rate = len(positives) / len(sampled) if sampled else 0.0
        confirmed_sessions = len({c.session_id for c in positives})

        rec.confirmed_hits = len(positives)
        rec.confirmed_sessions = confirmed_sessions
        rec.confirmation_rate = round(confirm_rate, 4)

        # 5. Acceptance check
        if confirm_rate >= min_confirmation_rate and len(positives) >= effective_min_confirmed:
            rec.accepted = True
            rounds.append(rec)
            if on_round_complete:
                on_round_complete(rec)

            spec.metadata.update(
                {
                    "synthesized_from_query": query,
                    "synthesis_rounds": round_idx,
                    "trial_total_hits": len(hits),
                    "trial_matched_sessions": run_stats.sessions_matched,
                    "trial_confirmation_rate": rec.confirmation_rate,
                    "trial_confirmed_hits": len(positives),
                    "trial_confirmed_sessions": confirmed_sessions,
                }
            )
            saved_path_str: Optional[str] = None
            if specs_dir is not None:
                saved_path_str = str(save_behavior_spec(spec, specs_dir))

            return SynthesisResult(
                query=query,
                accepted=True,
                spec=spec,
                saved_path=saved_path_str,
                rounds=rounds,
                final_confirmation_rate=rec.confirmation_rate,
                confirmed_hits=positives,
                usage=total_usage,
            )

        # 6. Build concrete diagnostic feedback for next revision round
        fp_lines = []
        hit_lookup = {(h.session_id, h.event_index): h for h in sampled}
        for neg in negatives[:4]:
            orig = hit_lookup.get((neg.session_id, neg.event_index))
            reason_tag = orig.anchor_reason if orig else ""
            fp_lines.append(
                f"  - FALSE POSITIVE task={neg.task_id} ev#{neg.event_index} "
                f"(anchor_reason={reason_tag!r}) -> FastModel rejected: {neg.reasoning}"
            )
        tp_lines = [
            f"  - CONFIRMED task={pos.task_id} ev#{pos.event_index}: {pos.reasoning}"
            for pos in positives[:2]
        ]

        fb_parts = [
            f"Round {round_idx} did NOT meet acceptance thresholds:",
            f"- Total anchor hits: {len(hits)} across {run_stats.sessions_matched}/{len(traces)} sessions",
            f"- Sampled for confirmation: {len(sampled)} | Confirmed: {len(positives)} ({confirm_rate:.1%})",
            f"- Required: confirmation_rate >= {min_confirmation_rate:.0%} AND confirmed >= {effective_min_confirmed}",
        ]
        if fp_lines:
            fb_parts.append("Sample False Positives to eliminate:\n" + "\n".join(fp_lines))
        if tp_lines:
            fb_parts.append("Sample True Positives to preserve:\n" + "\n".join(tp_lines))
        fb_parts.append(
            "Tighten `anchor_code` (and align `confirmation_criterion` if needed) to eliminate false positives "
            "or broaden recall if too few confirmed hits were found. Return the complete updated BehaviorSpec JSON."
        )
        fb = "\n".join(fb_parts)

        rec.feedback_to_strong_model = fb
        rounds.append(rec)
        last_reason = (
            f"Round {round_idx}: confirmation_rate={confirm_rate:.1%} "
            f"({len(positives)}/{len(sampled)} confirmed, need >= {min_confirmation_rate:.0%} "
            f"and >= {effective_min_confirmed} confirmed)."
        )
        if on_round_complete:
            on_round_complete(rec)
        messages.append({"role": "user", "content": fb})

    return SynthesisResult(
        query=query,
        accepted=False,
        spec=None,
        rejection_reason=(
            f"Anchor Synthesis Loop rejected query after {max_rounds} round(s). Last status: {last_reason}"
        ),
        rounds=rounds,
        final_confirmation_rate=rounds[-1].confirmation_rate if rounds else 0.0,
        usage=total_usage,
    )
