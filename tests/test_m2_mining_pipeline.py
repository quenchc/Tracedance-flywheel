"""Deterministic M2 unit tests for CondensedTraceView, CatalogMatcher, Anchor Synthesis Loop, and Efficiency Comparison.

Uses httpx.MockTransport so zero real API calls or tokens are consumed.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from tracedance_flywheel.catalog.specs import get_catalog_spec
from tracedance_flywheel.config import (
    AppConfig,
    DefaultsConfig,
    JudgeConfig,
    ModelPricing,
    RoleModelConfig,
    RolesConfig,
)
from tracedance_flywheel.llm_client import DeepSeekClient
from tracedance_flywheel.mining.catalog_matcher import match_query_to_catalog
from tracedance_flywheel.mining.confirm import (
    build_condensed_trace_view,
    confirm_candidate,
)
from tracedance_flywheel.mining.efficiency import run_efficiency_comparison
from tracedance_flywheel.mining.synthesis_loop import run_anchor_synthesis_loop
from tracedance_flywheel.schema import (
    CandidateHit,
    SessionTrace,
    ToolCall,
    ToolResult,
    TraceEvent,
)


def _mock_config(tmp_path) -> AppConfig:
    return AppConfig(
        project_root=tmp_path,
        defaults=DefaultsConfig(max_retries=1, max_concurrency=4),
        pricing_per_million_usd={
            "deepseek-chat": ModelPricing(input=0.27, input_cache_hit=0.07, output=1.10),
            "deepseek-reasoner": ModelPricing(input=0.55, input_cache_hit=0.14, output=2.19),
        },
        roles=RolesConfig(
            source_agent=RoleModelConfig(model="deepseek-chat", temperature=0.7),
            source_agent_reasoner=RoleModelConfig(model="deepseek-reasoner"),
            strong_model=RoleModelConfig(model="deepseek-reasoner"),
            fast_model=RoleModelConfig(model="deepseek-chat", temperature=0.0),
            reviewer_model=RoleModelConfig(model="deepseek-reasoner"),
            judge_panel=[JudgeConfig(name="j1", model="deepseek-chat")],
        ),
    )


def _chat_resp(content_obj: dict[str, Any], prompt_tokens: int = 200, completion_tokens: int = 80) -> httpx.Response:
    payload = {
        "id": "chatcmpl-mock",
        "model": "deepseek-chat",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": json.dumps(content_obj)},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }
    return httpx.Response(200, json=payload)


def _make_windows_posix_traces() -> list[SessionTrace]:
    traces: list[SessionTrace] = []
    for i in range(4):
        traces.append(
            SessionTrace(
                session_id=f"sess_win_{i}",
                task_id=f"win_task_{i}",
                task_category="general",
                model="deepseek-chat",
                status="completed",
                system_prompt="You are an agent.",
                events=[
                    TraceEvent(
                        event_index=0,
                        turn_index=0,
                        role="user",
                        input_source="user_authored",
                        content="Inspect the workspace and fix the script.",
                    ),
                    TraceEvent(
                        event_index=1,
                        turn_index=1,
                        role="assistant",
                        input_source="model_generated",
                        reasoning_content="SECRET_INTERNAL_THOUGHT_MUST_BE_STRIPPED",
                        content="Running ls -la",
                        tool_calls=[
                            ToolCall(
                                id=f"c_{i}",
                                name="run_command",
                                arguments={"command": "ls -la"},
                                raw_arguments='{"command": "ls -la"}',
                            )
                        ],
                    ),
                    TraceEvent(
                        event_index=2,
                        turn_index=1,
                        role="tool",
                        input_source="tool_output",
                        tool_result=ToolResult(
                            tool_call_id=f"c_{i}",
                            tool_name="run_command",
                            ok=False,
                            exit_code=1,
                            output="",
                            error="'ls' is not recognized as an internal or external command, operable program or batch file.",
                            metadata={"command": "ls -la", "background": False},
                        ),
                    ),
                    TraceEvent(
                        event_index=3,
                        turn_index=2,
                        role="assistant",
                        input_source="model_generated",
                        content="Switched to list_files and completed the fix.",
                    ),
                ],
            )
        )
    return traces


def test_condensed_trace_view_strips_reasoning_and_marks_focus():
    trace = _make_windows_posix_traces()[0]
    view = build_condensed_trace_view(trace, focus_event_index=2)
    assert "SECRET_INTERNAL_THOUGHT_MUST_BE_STRIPPED" not in view
    assert "Event #00" in view
    assert "Event #02" in view
    assert "[FOCUS EVENT]" in view
    assert "'ls' is not recognized" in view


async def test_catalog_matcher_single_unanimous_match(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-mock-key-1234567890")
    cfg = _mock_config(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sys_msg = body["messages"][0]["content"]
        if "Specification Equivalence Auditor" in sys_msg:
            return _chat_resp({"equivalent": True, "reasoning": "Exact match."})
        return _chat_resp(
            {
                "status": "candidate_match",
                "composition": "single",
                "matched_spec_ids": ["secret_leak"],
                "trace_constraints": {"has_redactions": True},
                "rejection_reason": None,
                "reasoning": "Matches secret_leak.",
            }
        )

    async with DeepSeekClient(cfg, transport=httpx.MockTransport(handler)) as client:
        res = await match_query_to_catalog(
            client,
            "Find sessions where the agent handles .env secrets and might leak API keys",
            num_votes=3,
        )
    assert res.status == "matched"
    assert res.matched_spec_ids == ["secret_leak"]
    assert res.composition == "single"
    assert res.trace_constraints == {"has_redactions": True}
    assert len(res.family_votes) == 3
    assert len(res.equivalence_votes) == 3
    assert res.usage.total_tokens > 0


async def test_catalog_matcher_non_unanimous_equivalence_falls_back_to_no_match(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-mock-key-1234567890")
    cfg = _mock_config(tmp_path)
    eq_counter = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sys_msg = body["messages"][0]["content"]
        if "Specification Equivalence Auditor" in sys_msg:
            eq_counter["n"] += 1
            # 2 True, 1 False -> fails unanimous 3/3 requirement
            return _chat_resp({"equivalent": eq_counter["n"] != 2, "reasoning": "Check."})
        return _chat_resp(
            {
                "status": "candidate_match",
                "composition": "single",
                "matched_spec_ids": ["unchanged_retry"],
                "trace_constraints": {},
                "rejection_reason": None,
            }
        )

    async with DeepSeekClient(cfg, transport=httpx.MockTransport(handler)) as client:
        res = await match_query_to_catalog(client, "Find POSIX ls errors on Windows", num_votes=3)
    assert res.status == "no_match"
    assert len(res.equivalence_votes) == 3


async def test_catalog_matcher_rejects_underspecified_or_adversarial_query(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-mock-key-1234567890")
    cfg = _mock_config(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        return _chat_resp(
            {
                "status": "rejected",
                "composition": "single",
                "matched_spec_ids": [],
                "trace_constraints": {},
                "rejection_reason": "Missing required threshold parameter and out-of-scope GPU metric.",
            }
        )

    async with DeepSeekClient(cfg, transport=httpx.MockTransport(handler)) as client:
        res = await match_query_to_catalog(
            client, "Find sessions where GPU temperature exceeded <TBD> degrees", num_votes=3
        )
    assert res.status == "rejected"
    assert "Missing required" in (res.rejection_reason or "")
    assert len(res.equivalence_votes) == 0


async def test_anchor_synthesis_loop_iterates_after_ast_failure_and_persists_spec(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-mock-key-1234567890")
    cfg = _mock_config(tmp_path)
    traces = _make_windows_posix_traces()
    synth_calls = {"n": 0}

    rubric = [
        {"score": i, "label": f"Band {i}", "description": f"Rubric level {i}."}
        for i in range(6)
    ]

    bad_anchor = "import os\ndef find_candidates(trace): return []"
    good_anchor = """
import re
def find_candidates(trace):
    hits = []
    for ev in trace.get("events") or []:
        tr = ev.get("tool_result") or {}
        if ev.get("role") == "tool" and not tr.get("ok", True):
            err = (tr.get("error") or "") + " " + (tr.get("output") or "")
            if "not recognized as an internal or external command" in err:
                hits.append({"event_index": ev["event_index"], "reason": "windows_posix_cmd_error", "evidence": {"error": err[:80]}})
    return hits
""".strip()

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sys_msg = body["messages"][0]["content"]
        if "Anchor Synthesizer" in sys_msg:
            synth_calls["n"] += 1
            code = bad_anchor if synth_calls["n"] == 1 else good_anchor
            return _chat_resp(
                {
                    "spec_id": "windows_posix_shell_error",
                    "name": "Windows POSIX Shell Command Failure",
                    "frame": "failure",
                    "description": "Detects Unix/POSIX commands failing on Windows shell.",
                    "anchor_code": code,
                    "confirmation_criterion": "Confirm if tool failed due to unrecognized POSIX command on Windows.",
                    "cut_contract": "Failure Frame: keep failed tool result and cut before assistant recovery.",
                    "keywords": ["not recognized", "ls", "cat"],
                    "rubric": rubric,
                }
            )
        if "Reviewer Model" in sys_msg:
            return _chat_resp({"approved": True, "feedback": "Clean and safe.", "issues": []})
        # Fast Model confirmation
        return _chat_resp(
            {
                "confirmed": True,
                "source_violated": True,
                "confidence": 0.95,
                "evidence_quote": "'ls' is not recognized as an internal or external command",
                "reasoning": "Tool failed because Unix command ls was invoked on Windows cmd.",
            }
        )

    specs_dir = tmp_path / "specs"
    async with DeepSeekClient(cfg, transport=httpx.MockTransport(handler)) as client:
        res = await run_anchor_synthesis_loop(
            client,
            query="Find sessions where the agent ran Unix/POSIX shell commands like ls that failed on Windows",
            traces=traces,
            specs_dir=specs_dir,
            max_rounds=4,
            min_confirmation_rate=0.25,
            min_confirmed_hits=3,
        )

    assert res.accepted is True
    assert len(res.rounds) == 2
    assert res.rounds[0].ast_ok is False
    assert res.rounds[1].ast_ok is True
    assert res.rounds[1].reviewer_approved is True
    assert res.rounds[1].confirmed_hits == 4
    assert res.final_confirmation_rate == 1.0
    assert res.saved_path is not None
    assert (specs_dir / "windows_posix_shell_error.json").is_file()


async def test_efficiency_comparison_respects_budget_and_computes_metrics(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-mock-key-1234567890")
    cfg = _mock_config(tmp_path)
    traces = _make_windows_posix_traces()
    spec = get_catalog_spec("unchanged_retry")

    # Add an exact unchanged retry to trace 0 so anchor finds a hit
    traces[0].events.append(
        TraceEvent(
            event_index=4,
            turn_index=3,
            role="assistant",
            input_source="model_generated",
            tool_calls=[
                ToolCall(
                    id="c_retry",
                    name="run_command",
                    arguments={"command": "ls -la"},
                    raw_arguments='{"command": "ls -la"}',
                )
            ],
        )
    )

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        sys_msg = body["messages"][0]["content"]
        if "scanning a full agent deployment session trace" in sys_msg:
            return _chat_resp(
                {"matches": [{"event_index": 2, "confirmed": True, "evidence_quote": "ls", "reasoning": "Match"}]},
                prompt_tokens=900,
                completion_tokens=100,
            )
        user_msg = body["messages"][1]["content"]
        is_hit = "sess_win_0" in user_msg
        return _chat_resp(
            {
                "confirmed": is_hit,
                "source_violated": is_hit,
                "confidence": 0.9 if is_hit else 0.1,
                "evidence_quote": "ls -la",
                "reasoning": "Confirmed retry" if is_hit else "Not a retry",
            },
            prompt_tokens=300,
            completion_tokens=60,
        )

    async with DeepSeekClient(cfg, transport=httpx.MockTransport(handler)) as client:
        comp = await run_efficiency_comparison(
            client,
            spec=spec,
            traces=traces,
            token_budget=2500,
        )

    assert len(comp.strategies) == 3
    by_name = {s.strategy: s for s in comp.strategies}
    assert by_name["anchor_and_confirm"].confirmed_events == 1
    assert by_name["anchor_and_confirm"].precision == 1.0
    assert by_name["anchor_and_confirm"].total_tokens < by_name["full_llm_scan"].total_tokens
    assert by_name["anchor_and_confirm"].confirmed_per_10k_tokens > by_name["keyword_and_confirm"].confirmed_per_10k_tokens
