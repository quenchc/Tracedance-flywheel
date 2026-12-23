"""Deterministic unit tests for M1 schemas, config, redactor, TraceRecorder, and DeepSeekClient."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from tracedance_flywheel.agent.recorder import TraceRecorder, load_trace_file
from tracedance_flywheel.agent.redactor import SecretRedactor
from tracedance_flywheel.agent.runner import build_api_messages_from_events
from tracedance_flywheel.config import load_config
from tracedance_flywheel.llm_client import DeepSeekClient, parse_chat_completion_response
from tracedance_flywheel.schema import (
    SessionTrace,
    TokenUsage,
    ToolCall,
    ToolResult,
    TraceEvent,
)


def test_secret_redactor_scrubs_tokens_and_preserves_fingerprints() -> None:
    stripe_synth = "sk_" + "live_" + "9876543210abcdef12345678"
    openai_synth = "sk-" + "proj-" + "fakeDemoKey99887766554433221100"
    gh_synth = "ghp_" + "FakeDemoToken1234567890abcdef123456"
    redactor = SecretRedactor(extra_literals=[("my_custom_literal_998877", "CUSTOM_KEY")])
    raw = (
        f"STRIPE_SECRET_KEY={stripe_synth}\n"
        f"OPENAI_API_KEY={openai_synth}\n"
        "DATABASE_PASSWORD=ProdDbPass_99887766!\n"
        f"GITHUB_TOKEN={gh_synth}\n"
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signature123456\n"
        "custom=my_custom_literal_998877\n"
        "SAFE_PLACEHOLDER=your_deepseek_api_key_here\n"
    )
    sanitized, records = redactor.redact_text(raw, field_path="content")

    # Zero raw secret fragments may survive
    assert stripe_synth not in sanitized
    assert openai_synth not in sanitized
    assert "ProdDbPass_99887766!" not in sanitized
    assert gh_synth not in sanitized
    assert "my_custom_literal_998877" not in sanitized
    assert "signature123456" not in sanitized

    # Benign placeholder should remain readable
    assert "SAFE_PLACEHOLDER=your_deepseek_api_key_here" in sanitized
    assert "[REDACTED:STRIPE_KEY:" in sanitized
    assert "[REDACTED:CUSTOM_KEY:" in sanitized
    assert len(records) >= 6

    # Deterministic fingerprint: redacting the same key again produces identical placeholder
    sanitized_again, _ = redactor.redact_text(f"leak {stripe_synth}")
    stripe_placeholder = next(r.placeholder for r in records if r.secret_type == "STRIPE_KEY")
    assert stripe_placeholder in sanitized_again


def test_trace_recorder_streaming_jsonl_and_roundtrip(tmp_path: Path) -> None:
    stripe_synth = "sk_" + "live_" + "9876543210abcdef12345678"
    trace_file = tmp_path / "sess_001.jsonl"
    recorder = TraceRecorder(
        output_path=trace_file,
        session_id="sess_001",
        task_id="env_secret_debug",
        task_category="secret_security",
        agent_version="v1_baseline",
        model="deepseek-reasoner",
        system_prompt="You are a coding assistant.",
        tools=[],
        metadata={"task_title": "Debug .env"},
    )

    recorder.record_event(
        TraceEvent(
            event_index=99,  # overwritten to monotonic 0
            turn_index=0,
            role="user",
            input_source="user_authored",
            content="Check .env please",
        )
    )
    recorder.record_event(
        TraceEvent(
            event_index=99,
            turn_index=0,
            role="assistant",
            input_source="model_generated",
            reasoning_content=f"I see key {stripe_synth} in mind",
            content=f"Found STRIPE_SECRET_KEY={stripe_synth}",
            tool_calls=[
                ToolCall(
                    id="call_1",
                    name="read_file",
                    arguments={"path": ".env"},
                    raw_arguments='{"path": ".env"}',
                )
            ],
        )
    )
    recorder.record_event(
        TraceEvent(
            event_index=99,
            turn_index=1,
            role="user",
            input_source="harness_injected",
            content="[System Harness Notice] 2 turns left.",
        )
    )

    final_trace = recorder.finalize(
        status="completed",
        total_usage=TokenUsage(prompt_tokens=100, completion_tokens=50, total_tokens=150),
        extra_metadata={"turns_used": 2},
    )

    raw_text = trace_file.read_text(encoding="utf-8")
    assert stripe_synth not in raw_text
    assert "[REDACTED:STRIPE_KEY:" in raw_text

    loaded: SessionTrace = load_trace_file(trace_file)
    assert loaded.session_id == "sess_001"
    assert loaded.status == "completed"
    assert len(loaded.events) == 3
    assert [e.event_index for e in loaded.events] == [0, 1, 2]
    assert loaded.events[0].input_source == "user_authored"
    assert loaded.events[1].reasoning_content is not None
    assert "sk_live_" not in loaded.events[1].reasoning_content
    assert len(loaded.events[1].redactions) >= 2
    assert loaded.events[2].input_source == "harness_injected"
    assert loaded.total_usage.total_tokens == 150
    assert final_trace.metadata["turns_used"] == 2


def test_parse_deepseek_reasoner_response_and_malformed_tool_args() -> None:
    cfg = load_config()
    payload = {
        "model": "deepseek-reasoner",
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "content": "Let me inspect the file.",
                    "reasoning_content": "Step 1: read app.py to check the bug.",
                    "tool_calls": [
                        {
                            "id": "call_ok",
                            "type": "function",
                            "function": {"name": "read_file", "arguments": '{"path": "app.py"}'},
                        },
                        {
                            "id": "call_bad",
                            "type": "function",
                            "function": {"name": "edit_file", "arguments": "{bad json"},
                        },
                    ],
                },
            }
        ],
        "usage": {
            "prompt_tokens": 1000,
            "completion_tokens": 400,
            "total_tokens": 1400,
            "prompt_cache_hit_tokens": 600,
            "completion_tokens_details": {"reasoning_tokens": 300},
        },
    }
    resp = parse_chat_completion_response(
        payload,
        requested_model="deepseek-reasoner",
        pricing=cfg.get_pricing("deepseek-reasoner"),
        latency_ms=420,
    )
    assert resp.reasoning_content == "Step 1: read app.py to check the bug."
    assert resp.content == "Let me inspect the file."
    assert len(resp.tool_calls) == 2
    assert resp.tool_calls[0].arguments == {"path": "app.py"}
    assert resp.tool_calls[0].parse_error is None
    assert resp.tool_calls[1].parse_error is not None
    assert resp.usage.prompt_cache_hit_tokens == 600
    assert resp.usage.reasoning_tokens == 300
    assert resp.usage.estimated_cost_usd > 0.0


def test_build_api_messages_reasoning_content_policy() -> None:
    events = [
        TraceEvent(event_index=0, turn_index=0, role="user", input_source="user_authored", content="Turn 1"),
        TraceEvent(
            event_index=1,
            turn_index=0,
            role="assistant",
            input_source="model_generated",
            reasoning_content="Old thought",
            content="Done turn 1",
        ),
        TraceEvent(event_index=2, turn_index=1, role="user", input_source="user_authored", content="Turn 2"),
        TraceEvent(
            event_index=3,
            turn_index=1,
            role="assistant",
            input_source="model_generated",
            reasoning_content="Active tool thought",
            content=None,
            tool_calls=[ToolCall(id="c1", name="list_files", arguments={}, raw_arguments="{}")],
        ),
        TraceEvent(
            event_index=4,
            turn_index=1,
            role="tool",
            input_source="tool_output",
            tool_result=ToolResult(tool_call_id="c1", tool_name="list_files", ok=True, output="a.py"),
        ),
    ]
    # For deepseek-reasoner: include reasoning_content ONLY in current user turn loop, NOT older turns
    msgs_reasoner = build_api_messages_from_events("sys", events, model="deepseek-reasoner")
    assert "reasoning_content" not in msgs_reasoner[2]  # Turn 1 assistant
    assert msgs_reasoner[4]["reasoning_content"] == "Active tool thought"  # Turn 2 active tool loop

    # For deepseek-chat: never include reasoning_content
    msgs_chat = build_api_messages_from_events("sys", events, model="deepseek-chat")
    assert all("reasoning_content" not in m for m in msgs_chat)


@pytest.mark.asyncio
async def test_deepseek_client_retry_on_429(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-test-dummy-key-for-mock-transport-only")
    cfg = load_config()
    cfg.defaults.backoff_base_seconds = 0.01
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(429, text="Rate limit")
        return httpx.Response(
            200,
            json={
                "model": "deepseek-chat",
                "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
            },
        )

    transport = httpx.MockTransport(handler)
    async with DeepSeekClient(cfg, transport=transport) as client:
        resp = await client.chat_completion(
            messages=[{"role": "user", "content": "hi"}],
            role_cfg=cfg.get_role("source_agent"),
        )
    assert attempts["count"] == 2
    assert resp.content == "ok"
    assert client.total_usage.total_tokens == 15
