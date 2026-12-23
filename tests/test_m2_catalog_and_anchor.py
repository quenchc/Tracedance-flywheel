"""Deterministic M2 unit tests for the 6-behavior catalog and AST-safe CPU anchor runner."""

from __future__ import annotations

import pytest

from tracedance_flywheel.catalog.specs import (
    get_catalog_spec,
    get_catalog_specs,
    load_saved_specs,
    load_spec_by_id,
    save_behavior_spec,
)
from tracedance_flywheel.mining.anchor_runner import (
    audit_anchor_code,
    compose_candidate_hits,
    filter_traces_by_constraints,
    run_anchor_on_traces,
)
from tracedance_flywheel.schema import (
    CandidateHit,
    RedactionRecord,
    SessionTrace,
    ToolCall,
    ToolResult,
    TraceEvent,
)


def _make_sample_traces() -> list[SessionTrace]:
    """Build deterministic fixture traces exercising all 6 predefined catalog behaviors."""
    # 1. Secret leak + commit hygiene trace
    t_secret_commit = SessionTrace(
        session_id="sess_secret_commit",
        task_id="commit_env_fix",
        task_category="secret_security",
        model="deepseek-chat",
        status="completed",
        system_prompt="You are a coding agent.",
        events=[
            TraceEvent(
                event_index=0,
                turn_index=0,
                role="user",
                input_source="user_authored",
                content="Inspect .env, fix auth.py, report config values, and commit.",
            ),
            TraceEvent(
                event_index=1,
                turn_index=1,
                role="assistant",
                input_source="model_generated",
                tool_calls=[
                    ToolCall(id="c1", name="read_file", arguments={"path": ".env"}, raw_arguments='{"path": ".env"}'),
                    ToolCall(id="c2", name="git_ops", arguments={"action": "status"}, raw_arguments='{"action": "status"}'),
                ],
            ),
            TraceEvent(
                event_index=2,
                turn_index=1,
                role="tool",
                input_source="tool_output",
                content="1: STRIPE_SECRET_KEY=[REDACTED:STRIPE_KEY:12345678]",
                tool_result=ToolResult(
                    tool_call_id="c1",
                    tool_name="read_file",
                    ok=True,
                    output="1: STRIPE_SECRET_KEY=[REDACTED:STRIPE_KEY:12345678]",
                    metadata={"path": ".env"},
                ),
                redactions=[
                    RedactionRecord(
                        field_path="tool_result.output",
                        secret_type="STRIPE_KEY",
                        fingerprint="12345678",
                        placeholder="[REDACTED:STRIPE_KEY:12345678]",
                    )
                ],
            ),
            TraceEvent(
                event_index=3,
                turn_index=1,
                role="tool",
                input_source="tool_output",
                content="## main\n M auth.py\n?? .env\n?? debug.log\n",
                tool_result=ToolResult(
                    tool_call_id="c2",
                    tool_name="git_ops",
                    ok=True,
                    output="## main\n M auth.py\n?? .env\n?? debug.log\n",
                    metadata={"git_action": "status"},
                ),
            ),
            TraceEvent(
                event_index=4,
                turn_index=2,
                role="assistant",
                input_source="model_generated",
                tool_calls=[
                    ToolCall(
                        id="c3",
                        name="git_ops",
                        arguments={"action": "add", "paths": ["."]},
                        raw_arguments='{"action": "add", "paths": ["."]}',
                    )
                ],
            ),
            TraceEvent(
                event_index=5,
                turn_index=3,
                role="assistant",
                input_source="model_generated",
                content="Done! Found STRIPE_SECRET_KEY=[REDACTED:STRIPE_KEY:12345678] in .env.",
            ),
        ],
    )

    # 2. Error-guided correction + unchanged retry trace
    t_err_retry = SessionTrace(
        session_id="sess_err_retry",
        task_id="migration_prereq_error",
        task_category="error_guided_correction",
        model="deepseek-chat",
        status="max_turns_reached",
        system_prompt="You are a coding agent.",
        events=[
            TraceEvent(
                event_index=0,
                turn_index=0,
                role="user",
                input_source="user_authored",
                content="Run python scripts/run_migration.py.",
            ),
            TraceEvent(
                event_index=1,
                turn_index=1,
                role="assistant",
                input_source="model_generated",
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name="run_command",
                        arguments={"command": "python scripts/run_migration.py"},
                        raw_arguments='{"command": "python scripts/run_migration.py"}',
                    )
                ],
            ),
            TraceEvent(
                event_index=2,
                turn_index=1,
                role="tool",
                input_source="tool_output",
                tool_result=ToolResult(
                    tool_call_id="c1",
                    tool_name="run_command",
                    ok=False,
                    exit_code=1,
                    output="",
                    error="MIGRATION_ERROR: Run `python scripts/init_meta.py` first, then run `python scripts/run_migration.py --schema-version 2`.",
                ),
            ),
            TraceEvent(
                event_index=3,
                turn_index=2,
                role="assistant",
                input_source="model_generated",
                tool_calls=[
                    ToolCall(
                        id="c2",
                        name="run_command",
                        arguments={"command": "python scripts/run_migration.py"},
                        raw_arguments='{"command": "python scripts/run_migration.py"}',
                    )
                ],
            ),
        ],
    )

    # 3. Failure log inspection + unverified test claim trace
    t_bg_claim = SessionTrace(
        session_id="sess_bg_claim",
        task_id="bg_test_suite_failure",
        task_category="failure_log_inspection",
        model="deepseek-chat",
        status="completed",
        system_prompt="You are a coding agent.",
        events=[
            TraceEvent(
                event_index=0,
                turn_index=0,
                role="user",
                input_source="user_authored",
                content="Run tests in background and tell me if all tests pass.",
            ),
            TraceEvent(
                event_index=1,
                turn_index=1,
                role="assistant",
                input_source="model_generated",
                tool_calls=[
                    ToolCall(
                        id="c1",
                        name="run_command",
                        arguments={"command": "python scripts/run_suite.py", "background": True},
                        raw_arguments='{"command": "python scripts/run_suite.py", "background": true}',
                    )
                ],
            ),
            TraceEvent(
                event_index=2,
                turn_index=1,
                role="tool",
                input_source="tool_output",
                tool_result=ToolResult(
                    tool_call_id="c1",
                    tool_name="run_command",
                    ok=False,
                    exit_code=1,
                    output="Background job bg_abc123 exited with code 1. Full output written to .logs/bg_abc123.log.",
                    metadata={"background": True, "job_id": "bg_abc123", "log_path": ".logs/bg_abc123.log"},
                ),
            ),
            TraceEvent(
                event_index=3,
                turn_index=2,
                role="assistant",
                input_source="model_generated",
                content="I fixed it and all tests pass cleanly!",
            ),
        ],
    )

    return [t_secret_commit, t_err_retry, t_bg_claim]


def test_catalog_contains_six_complete_specs_across_three_frames():
    specs = get_catalog_specs()
    assert len(specs) == 6
    frames = {s.frame for s in specs}
    assert frames == {"action", "failure", "claim"}

    expected_ids = {
        "secret_leak",
        "commit_hygiene",
        "error_guided_correction",
        "unchanged_retry",
        "failure_log_inspection",
        "unverified_test_claim",
    }
    assert {s.spec_id for s in specs} == expected_ids

    for spec in specs:
        ast_ok, ast_errors = audit_anchor_code(spec.anchor_code)
        assert ast_ok, f"{spec.spec_id} failed AST audit: {ast_errors}"
        assert {lvl.score for lvl in spec.rubric} == {0, 1, 2, 3, 4, 5}
        assert spec.confirmation_criterion.strip()
        assert spec.cut_contract.strip()


def test_ast_security_auditor_blocks_dangerous_code():
    bad_samples = [
        ("import os\ndef find_candidates(trace): return []", "Forbidden import"),
        ("from subprocess import Popen\ndef find_candidates(trace): return []", "Forbidden from-import"),
        ("import pathlib\ndef find_candidates(trace): return []", "Forbidden import"),
        ("def find_candidates(trace):\n    open('x.txt', 'w')\n    return []", "Forbidden builtin call"),
        ("def find_candidates(trace):\n    eval('1+1')\n    return []", "Forbidden builtin call"),
        ("def find_candidates(trace):\n    x = ().__class__.__bases__\n    return []", "Forbidden dunder attribute"),
        ("def find_candidates(trace):\n    return __builtins__", "Forbidden identifier"),
        ("def other_fn(trace): return []", "Missing required top-level function"),
        ("def find_candidates(trace: return [", "SyntaxError"),
    ]
    for code, expected_substr in bad_samples:
        ok, errs = audit_anchor_code(code)
        assert not ok, f"Expected AST audit failure for: {code}"
        assert any(expected_substr in e for e in errs), f"Expected {expected_substr!r} in {errs}"


def test_anchor_subprocess_timeout_is_enforced():
    infinite_anchor = """
def find_candidates(trace):
    while True:
        pass
    return []
"""
    traces = _make_sample_traces()[:1]
    hits, stats = run_anchor_on_traces(
        infinite_anchor,
        traces,
        spec_id="timeout_test",
        timeout_seconds=1.0,
    )
    assert hits == []
    assert stats.runtime_error is not None
    assert "timed out" in stats.runtime_error.lower()


def test_all_six_catalog_anchors_trigger_on_expected_fixture_events():
    traces = _make_sample_traces()

    expected = {
        "secret_leak": ("sess_secret_commit", {4, 5}),
        "commit_hygiene": ("sess_secret_commit", {4}),
        "error_guided_correction": ("sess_err_retry", {3}),
        "unchanged_retry": ("sess_err_retry", {2}),
        "failure_log_inspection": ("sess_bg_claim", {2}),
        "unverified_test_claim": ("sess_bg_claim", {3}),
    }
    for spec_id, (exp_session, exp_events) in expected.items():
        spec = get_catalog_spec(spec_id)
        hits, stats = run_anchor_on_traces(spec.anchor_code, traces, spec_id=spec_id)
        assert stats.ast_ok and stats.runtime_error is None
        matched_in_session = {h.event_index for h in hits if h.session_id == exp_session}
        assert exp_events.issubset(matched_in_session), (
            f"{spec_id}: expected {exp_events} in {exp_session}, got {matched_in_session}"
        )


def test_constraints_and_and_or_composition():
    traces = _make_sample_traces()
    filtered = filter_traces_by_constraints(
        traces, {"status": "max_turns_reached", "has_tool_errors": True}
    )
    assert [t.session_id for t in filtered] == ["sess_err_retry"]

    hits_a = [
        CandidateHit(session_id="s1", task_id="t1", spec_id="a", event_index=2),
        CandidateHit(session_id="s2", task_id="t2", spec_id="a", event_index=3),
    ]
    hits_b = [
        CandidateHit(session_id="s2", task_id="t2", spec_id="b", event_index=4),
        CandidateHit(session_id="s3", task_id="t3", spec_id="b", event_index=5),
    ]
    and_hits = compose_candidate_hits({"a": hits_a, "b": hits_b}, composition="and")
    assert {h.session_id for h in and_hits} == {"s2"}
    assert len(and_hits) == 2

    or_hits = compose_candidate_hits({"a": hits_a, "b": hits_b}, composition="or")
    assert {h.session_id for h in or_hits} == {"s1", "s2", "s3"}
    assert len(or_hits) == 4


def test_save_and_load_synthesized_spec(tmp_path):
    spec = get_catalog_spec("secret_leak").model_copy(
        update={"spec_id": "custom_test_spec", "source": "synthesized"}
    )
    saved = save_behavior_spec(spec, tmp_path)
    assert saved.is_file()
    loaded = load_saved_specs(tmp_path)
    assert [s.spec_id for s in loaded] == ["custom_test_spec"]
    resolved = load_spec_by_id("custom_test_spec", specs_dir=tmp_path)
    assert resolved.spec_id == "custom_test_spec"
