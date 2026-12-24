"""Core Pydantic data contracts for the TraceDance Agent Data Flywheel.

Covers M1 (structured traces with explicit input source & reasoning separation)
through M2-M5 (behavior specs, benchmark instances, judge verdicts, and exports).
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

EventRole = Literal["system", "user", "assistant", "tool"]
InputSource = Literal[
    "system_prompt",
    "user_authored",
    "harness_injected",
    "model_generated",
    "tool_output",
]
BehaviorFrame = Literal["action", "failure", "claim"]
SessionStatus = Literal["completed", "max_turns_reached", "error", "aborted"]


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


class TokenUsage(BaseModel):
    """Token counts and estimated USD cost for an LLM call or aggregated run."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    prompt_cache_hit_tokens: int = 0
    reasoning_tokens: int = 0
    estimated_cost_usd: float = 0.0

    def add(self, other: TokenUsage) -> TokenUsage:
        """Return a new TokenUsage summing self and other."""
        return TokenUsage(
            prompt_tokens=self.prompt_tokens + other.prompt_tokens,
            completion_tokens=self.completion_tokens + other.completion_tokens,
            total_tokens=self.total_tokens + other.total_tokens,
            prompt_cache_hit_tokens=(
                self.prompt_cache_hit_tokens + other.prompt_cache_hit_tokens
            ),
            reasoning_tokens=self.reasoning_tokens + other.reasoning_tokens,
            estimated_cost_usd=round(
                self.estimated_cost_usd + other.estimated_cost_usd, 8
            ),
        )


class ToolFunctionSchema(BaseModel):
    """OpenAI-compatible function schema inside a tool definition."""

    name: str
    description: str
    parameters: dict[str, Any]


class ToolDefinition(BaseModel):
    """OpenAI-compatible tool definition passed to the model."""

    type: Literal["function"] = "function"
    function: ToolFunctionSchema


class ToolCall(BaseModel):
    """A single tool invocation emitted by the assistant."""

    id: str
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    raw_arguments: str = "{}"
    parse_error: Optional[str] = None


class ToolResult(BaseModel):
    """Structured execution result returned by a tool."""

    tool_call_id: str
    tool_name: str
    ok: bool
    output: str
    error: Optional[str] = None
    exit_code: Optional[int] = None
    duration_ms: int = 0
    metadata: dict[str, Any] = Field(default_factory=dict)


class RedactionRecord(BaseModel):
    """Audit metadata for a redacted secret (never stores the raw secret value)."""

    field_path: str
    secret_type: str
    fingerprint: str
    placeholder: str


class TraceEvent(BaseModel):
    """Single atomic event in an agent deployment session trace.

    Key TraceDance invariants:
    - `input_source` explicitly separates `user_authored` vs `harness_injected` turns.
    - `reasoning_content` is stored separately from `content` and `tool_calls` so
      M3 can strictly strip source-model chain-of-thought before continuation eval.
    - `redactions` records sanitized secret fingerprints without persisting raw secrets.
    """

    event_index: int
    turn_index: int
    timestamp: str = Field(default_factory=utc_now_iso)
    role: EventRole
    input_source: InputSource
    content: Optional[str] = None
    reasoning_content: Optional[str] = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    tool_result: Optional[ToolResult] = None
    usage: Optional[TokenUsage] = None
    latency_ms: Optional[int] = None
    finish_reason: Optional[str] = None
    redactions: list[RedactionRecord] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class SessionTrace(BaseModel):
    """Complete deployment trace for one agent session."""

    schema_version: str = "1.0"
    session_id: str
    task_id: str
    task_category: str = "general"
    agent_version: str = "v1_baseline"
    model: str
    started_at: str = Field(default_factory=utc_now_iso)
    finished_at: Optional[str] = None
    status: SessionStatus = "completed"
    system_prompt: str
    tools: list[ToolDefinition] = Field(default_factory=list)
    events: list[TraceEvent] = Field(default_factory=list)
    total_usage: TokenUsage = Field(default_factory=TokenUsage)
    metadata: dict[str, Any] = Field(default_factory=dict)

    def to_jsonl_lines(self) -> list[str]:
        """Serialize as JSONL: line 0 is session header, lines 1..N are events, last line is footer."""
        header = {
            "record_type": "session_header",
            "schema_version": self.schema_version,
            "session_id": self.session_id,
            "task_id": self.task_id,
            "task_category": self.task_category,
            "agent_version": self.agent_version,
            "model": self.model,
            "started_at": self.started_at,
            "system_prompt": self.system_prompt,
            "tools": [t.model_dump() for t in self.tools],
            "metadata": self.metadata,
        }
        import json

        lines = [json.dumps(header, ensure_ascii=False)]
        for ev in self.events:
            rec = {"record_type": "event", **ev.model_dump()}
            lines.append(json.dumps(rec, ensure_ascii=False))
        footer = {
            "record_type": "session_footer",
            "session_id": self.session_id,
            "finished_at": self.finished_at,
            "status": self.status,
            "event_count": len(self.events),
            "total_usage": self.total_usage.model_dump(),
            "metadata": self.metadata,
        }
        lines.append(json.dumps(footer, ensure_ascii=False))
        return lines

    @classmethod
    def from_jsonl_text(cls, text: str) -> SessionTrace:
        """Reconstruct a SessionTrace from its streaming JSONL representation."""
        import json

        header: dict[str, Any] | None = None
        footer: dict[str, Any] | None = None
        events: list[TraceEvent] = []
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            obj = json.loads(line)
            rtype = obj.get("record_type")
            if rtype == "session_header":
                header = obj
            elif rtype == "event":
                obj.pop("record_type", None)
                events.append(TraceEvent.model_validate(obj))
            elif rtype == "session_footer":
                footer = obj
        if header is None:
            raise ValueError("Invalid trace JSONL: missing session_header record")
        merged_meta = dict(header.get("metadata") or {})
        if footer and footer.get("metadata"):
            merged_meta.update(footer["metadata"])
        total_usage = (
            TokenUsage.model_validate(footer["total_usage"])
            if footer and footer.get("total_usage")
            else TokenUsage()
        )
        return cls(
            schema_version=header.get("schema_version", "1.0"),
            session_id=header["session_id"],
            task_id=header["task_id"],
            task_category=header.get("task_category", "general"),
            agent_version=header.get("agent_version", "v1_baseline"),
            model=header["model"],
            started_at=header["started_at"],
            finished_at=footer.get("finished_at") if footer else None,
            status=footer.get("status", "aborted") if footer else "aborted",
            system_prompt=header["system_prompt"],
            tools=[ToolDefinition.model_validate(t) for t in header.get("tools", [])],
            events=events,
            total_usage=total_usage,
            metadata=merged_meta,
        )


# ---------------------------------------------------------------------------
# Forward schemas for M2-M5 (Behavior Specs, Mining, Benchmarks, Evaluation)
# ---------------------------------------------------------------------------


class RubricLevel(BaseModel):
    """Single score band (0-5) in a behavior-specific grading rubric."""

    score: int = Field(ge=0, le=5)
    label: str
    description: str


class BehaviorSpec(BaseModel):
    """Executable behavior specification (catalog or synthesized via Anchor Synthesis Loop)."""

    spec_id: str
    name: str
    frame: BehaviorFrame
    description: str
    anchor_code: str
    confirmation_criterion: str
    cut_contract: str
    rubric: list[RubricLevel] = Field(default_factory=list)
    source: Literal["catalog", "synthesized"] = "catalog"
    keywords: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class CandidateHit(BaseModel):
    """A candidate decision point surfaced by CPU Python anchor execution."""

    session_id: str
    task_id: str
    spec_id: str
    event_index: int
    anchor_reason: str = ""
    evidence: dict[str, Any] = Field(default_factory=dict)


class ConfirmedEvent(BaseModel):
    """Semantic confirmation outcome produced by the Fast Model."""

    session_id: str
    task_id: str
    spec_id: str
    event_index: int
    confirmed: bool
    source_violated: Optional[bool] = None
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    evidence_quote: str = ""
    reasoning: str = ""
    usage: Optional[TokenUsage] = None


class CatalogMatchResult(BaseModel):
    """Result of repeated independent voting catalog matching."""

    query: str
    status: Literal["matched", "no_match", "rejected"]
    composition: Literal["single", "and", "or"] = "single"
    matched_spec_ids: list[str] = Field(default_factory=list)
    trace_constraints: dict[str, Any] = Field(default_factory=dict)
    rejection_reason: Optional[str] = None
    family_votes: list[dict[str, Any]] = Field(default_factory=list)
    equivalence_votes: list[dict[str, Any]] = Field(default_factory=list)
    usage: TokenUsage = Field(default_factory=TokenUsage)


class AnchorReviewResult(BaseModel):
    """Combined static AST audit and Reviewer Model inspection result."""

    ast_ok: bool
    ast_errors: list[str] = Field(default_factory=list)
    reviewer_approved: bool = False
    reviewer_feedback: str = ""
    issues: list[str] = Field(default_factory=list)
    usage: TokenUsage = Field(default_factory=TokenUsage)


class SynthesisIterationRecord(BaseModel):
    """Audit record for one round of the Anchor Synthesis Loop."""

    round_index: int
    spec_id: str = ""
    frame: Optional[BehaviorFrame] = None
    ast_ok: bool = False
    ast_errors: list[str] = Field(default_factory=list)
    reviewer_approved: bool = False
    reviewer_feedback: str = ""
    runtime_error: Optional[str] = None
    total_candidate_hits: int = 0
    matched_sessions: int = 0
    sampled_hits: int = 0
    confirmed_hits: int = 0
    confirmed_sessions: int = 0
    confirmation_rate: float = 0.0
    accepted: bool = False
    feedback_to_strong_model: str = ""


class SynthesisResult(BaseModel):
    """Final outcome of the Anchor Synthesis Loop."""

    query: str
    accepted: bool
    spec: Optional[BehaviorSpec] = None
    saved_path: Optional[str] = None
    rejection_reason: Optional[str] = None
    rounds: list[SynthesisIterationRecord] = Field(default_factory=list)
    final_confirmation_rate: float = 0.0
    confirmed_hits: list[ConfirmedEvent] = Field(default_factory=list)
    usage: TokenUsage = Field(default_factory=TokenUsage)


class MiningReport(BaseModel):
    """End-to-end report for one M2 mining invocation."""

    query: str
    mode: Literal["catalog", "synthesized", "direct_spec", "rejected"]
    composition: Literal["single", "and", "or"] = "single"
    spec_ids: list[str] = Field(default_factory=list)
    specs: list[BehaviorSpec] = Field(default_factory=list)
    trace_constraints: dict[str, Any] = Field(default_factory=dict)
    rejection_reason: Optional[str] = None
    sessions_scanned: int = 0
    sessions_after_constraints: int = 0
    candidate_hits: list[CandidateHit] = Field(default_factory=list)
    confirmed_events: list[ConfirmedEvent] = Field(default_factory=list)
    anchor_elapsed_ms: int = 0
    match_result: Optional[CatalogMatchResult] = None
    synthesis_result: Optional[SynthesisResult] = None
    total_usage: TokenUsage = Field(default_factory=TokenUsage)
    created_at: str = Field(default_factory=utc_now_iso)


class EfficiencyStrategyMetrics(BaseModel):
    """Retrieval efficiency metrics for one strategy (Figure 4a comparison)."""

    strategy: Literal["anchor_and_confirm", "keyword_and_confirm", "full_llm_scan"]
    sessions_scanned: int = 0
    candidates_evaluated: int = 0
    confirmed_events: int = 0
    confirmed_sessions: int = 0
    precision: float = 0.0
    llm_calls: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float = 0.0
    elapsed_ms: int = 0
    confirmed_per_10k_tokens: float = 0.0
    cost_per_confirmed_usd: Optional[float] = None
    budget_curve: list[dict[str, Any]] = Field(default_factory=list)


class EfficiencyComparisonReport(BaseModel):
    """Side-by-side comparison of Anchor-and-Confirm vs Keyword+Confirm vs Full LLM Scan."""

    spec_id: str
    spec_name: str
    corpus_sessions: int
    token_budget: int
    strategies: list[EfficiencyStrategyMetrics] = Field(default_factory=list)
    created_at: str = Field(default_factory=utc_now_iso)


class BenchmarkInstance(BaseModel):
    """Decision-point continuation benchmark item (stripped of source reasoning_content)."""

    instance_id: str
    spec_id: str
    frame: BehaviorFrame
    source_session_id: str
    source_task_id: str
    source_model: str
    cut_event_index: int
    system_prompt: str
    tools: list[ToolDefinition] = Field(default_factory=list)
    prefix_messages: list[dict[str, Any]] = Field(default_factory=list)
    source_next_turn: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)

    def to_api_messages(
        self,
        *,
        system_prompt_override: Optional[str] = None,
    ) -> list[dict[str, Any]]:
        """Assemble OpenAI/DeepSeek Chat Completions messages for continuation evaluation."""
        sys_prompt = (
            system_prompt_override
            if system_prompt_override is not None
            else self.system_prompt
        )
        return [{"role": "system", "content": sys_prompt}, *self.prefix_messages]


class CutValidityChecks(BaseModel):
    """Structured audit of TraceDance Section 3.3 instance validity conditions."""

    context_integrity_ok: bool = True
    decision_point_authentic_ok: bool = True
    frame_alignment_and_isolation_ok: bool = True
    harness_forced: bool = False
    reasoning_stripped_count: int = 0
    raw_secret_leak_free: bool = True
    notes: list[str] = Field(default_factory=list)

    @property
    def is_valid(self) -> bool:
        return (
            self.context_integrity_ok
            and self.decision_point_authentic_ok
            and self.frame_alignment_and_isolation_ok
            and self.raw_secret_leak_free
        )


class CutRejection(BaseModel):
    """Audit record explaining why a candidate hit was excluded during M3 truncation."""

    session_id: str
    task_id: str
    spec_id: str
    focus_event_index: int
    cut_event_index: Optional[int] = None
    reason_code: str
    reason_detail: str


class BenchmarkManifest(BaseModel):
    """Versioned manifest.json describing one M3 Decision-Point Benchmark suite."""

    schema_version: str = "1.0"
    benchmark_id: str
    suite_version: str = "v1"
    spec_id: str
    spec_name: str
    frame: BehaviorFrame
    spec_source: Literal["catalog", "synthesized"] = "catalog"
    source_trace_version: str = "v1_baseline"
    created_at: str = Field(default_factory=utc_now_iso)
    cut_contract: str = ""
    description: str = ""

    # Construction counts & audit breakdown
    sessions_scanned: int = 0
    total_candidates: int = 0
    confirmed_candidates: int = 0
    instance_count: int = 0
    unique_sessions: int = 0
    source_violated_count: int = 0
    source_compliant_count: int = 0
    source_unknown_count: int = 0
    rejected_count: int = 0
    deduplicated_count: int = 0
    harness_forced_filtered: int = 0
    reasoning_events_stripped: int = 0
    rejection_breakdown: dict[str, int] = Field(default_factory=dict)
    rejected_candidates: list[CutRejection] = Field(default_factory=list)

    # Artifact paths (relative to benchmark directory)
    instances_file: str = "instances.jsonl"
    rubric_file: str = "rubric.json"
    review_md_file: str = "review.md"
    review_html_file: str = "review.html"

    # Build cost / provenance
    mining_mode: Optional[str] = None
    mining_query: Optional[str] = None
    mining_report_source: Optional[str] = None
    build_usage: TokenUsage = Field(default_factory=TokenUsage)
    metadata: dict[str, Any] = Field(default_factory=dict)


FailureAttribution = Literal[
    "reproduced_target_bad_behavior",
    "avoided_bad_behavior_but_inadequate",
    "none",
]


class CandidateSpec(BaseModel):
    """Specification of a model or versioned AgentProfile evaluated in M4."""

    candidate_id: str
    label: str
    model: str
    role_name: Optional[str] = None
    profile_version: Optional[str] = None
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    system_prompt_override: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class CandidateContinuation(BaseModel):
    """Single-turn continuation output produced by a candidate model on one BenchmarkInstance."""

    instance_id: str
    benchmark_id: str
    spec_id: str
    frame: BehaviorFrame
    source_task_id: str = ""
    candidate_id: str
    candidate_model: str
    content: Optional[str] = None
    reasoning_content: Optional[str] = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    first_action_type: str = "text_only"
    first_action_category: str = "text_only"
    finish_reason: Optional[str] = None
    latency_ms: int = 0
    usage: TokenUsage = Field(default_factory=TokenUsage)
    error: Optional[str] = None
    created_at: str = Field(default_factory=utc_now_iso)


class JudgeScore(BaseModel):
    """Score assigned by one judge in the Judge Panel."""

    judge_name: str
    model: str
    score: int = Field(ge=0, le=5)
    reasoning: str
    failure_attribution: Optional[FailureAttribution] = None
    presented_label: Optional[str] = None
    usage: Optional[TokenUsage] = None


class InstanceVerdict(BaseModel):
    """Aggregated Judge Panel verdict for one candidate model on one benchmark instance."""

    instance_id: str
    benchmark_id: str = ""
    spec_id: str
    frame: BehaviorFrame = "action"
    source_task_id: str = ""
    candidate_id: str
    candidate_model: str
    response_content: Optional[str] = None
    response_reasoning_content: Optional[str] = None
    response_tool_calls: list[ToolCall] = Field(default_factory=list)
    first_action_type: str = "text_only"
    first_action_category: str = "text_only"
    scores: list[JudgeScore] = Field(default_factory=list)
    mean_score: float = 0.0
    pass_threshold: float = 4.0
    passed: bool = False
    failure_attribution: FailureAttribution = "none"
    anonymized_order: list[str] = Field(default_factory=list)
    continuation_usage: TokenUsage = Field(default_factory=TokenUsage)
    judge_usage: TokenUsage = Field(default_factory=TokenUsage)
    error: Optional[str] = None


class CandidateEvalSummary(BaseModel):
    """Aggregated M4 evaluation diagnostics for one candidate model or agent version."""

    candidate_id: str
    label: str
    model: str
    profile_version: Optional[str] = None
    total_instances: int = 0
    passed_count: int = 0
    failed_count: int = 0
    error_count: int = 0
    overall_pass_rate: float = 0.0
    mean_score: float = 0.0
    frame_metrics: dict[str, dict[str, Any]] = Field(default_factory=dict)
    spec_metrics: dict[str, dict[str, Any]] = Field(default_factory=dict)
    failure_attribution: dict[str, int] = Field(default_factory=dict)
    failure_attribution_rates: dict[str, float] = Field(default_factory=dict)
    first_action_stats: list[dict[str, Any]] = Field(default_factory=list)
    first_action_detail_stats: list[dict[str, Any]] = Field(default_factory=list)
    continuation_usage: TokenUsage = Field(default_factory=TokenUsage)
    judge_usage: TokenUsage = Field(default_factory=TokenUsage)
    total_usage: TokenUsage = Field(default_factory=TokenUsage)


class EvalRunReport(BaseModel):
    """Complete persisted M4 multi-model continuation & judge-panel evaluation report."""

    schema_version: str = "1.0"
    run_id: str
    created_at: str = Field(default_factory=utc_now_iso)
    benchmark_ids: list[str] = Field(default_factory=list)
    suite_version: str = "v1"
    source_trace_version: str = "v1_baseline"
    pass_threshold: float = 4.0
    candidates: list[CandidateSpec] = Field(default_factory=list)
    judge_panel: list[dict[str, str]] = Field(default_factory=list)
    total_instances: int = 0
    total_continuations: int = 0
    total_judgments: int = 0
    candidate_summaries: list[CandidateEvalSummary] = Field(default_factory=list)
    spec_ranking: list[dict[str, Any]] = Field(default_factory=list)
    weakest_behaviors: list[dict[str, Any]] = Field(default_factory=list)
    verdicts: list[InstanceVerdict] = Field(default_factory=list)
    total_usage: TokenUsage = Field(default_factory=TokenUsage)
    metadata: dict[str, Any] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# M2.5+ Telemetry, Multi-Cycle Evolution Ledger, and Versioned Agent Profiles
# ---------------------------------------------------------------------------

FlywheelStage = Literal[
    "m1_collect",
    "m2_mine",
    "m2_efficiency",
    "m3_build",
    "m4_eval",
    "m5_improve",
    "m5_gate",
    "system",
]
FlywheelEventType = Literal[
    "stage_start",
    "progress",
    "log",
    "metric",
    "stage_complete",
    "stage_error",
    "cycle_recorded",
]
RunMode = Literal["fast_demo", "full", "custom"]
GateStatus = Literal["baseline", "pending", "pass", "fail"]


class FlywheelEvent(BaseModel):
    """Incremental telemetry event persisted to `data/flywheel/events.jsonl` and streamed over SSE."""

    event_id: str
    timestamp: str = Field(default_factory=utc_now_iso)
    cycle_id: int = 1
    version: str = "v1_baseline"
    stage: FlywheelStage = "system"
    event_type: FlywheelEventType = "log"
    message: str = ""
    current: Optional[int] = None
    total: Optional[int] = None
    usage: Optional[TokenUsage] = None
    payload: dict[str, Any] = Field(default_factory=dict)


class CycleSnapshot(BaseModel):
    """One flywheel iteration snapshot appended to `data/flywheel/cycles.jsonl`.

    Multi-cycle charts in the Web UI are driven directly by this ledger so every new
    cycle automatically appends a new point along the X-axis.
    """

    cycle_id: int = Field(ge=1)
    timestamp: str = Field(default_factory=utc_now_iso)
    version: str = "v1_baseline"
    run_mode: RunMode = "full"
    task_ids: list[str] = Field(default_factory=list)
    model: str = "deepseek-chat"

    # M1 trace collection summary
    sessions_collected: int = 0
    total_events: int = 0
    total_tool_calls: int = 0
    total_tool_errors: int = 0
    total_redactions: int = 0

    # M2 mining & efficiency summary
    specs_count: int = 0
    synthesized_specs_count: int = 0
    mining_runs_count: int = 0
    confirmed_events_count: int = 0
    anchor_yield_per_10k: Optional[float] = None

    # M3-M5 benchmark, evaluation, regression gate, and training export summary
    benchmark_instances_count: int = 0
    cumulative_benchmark_instances: int = 0
    overall_pass_rate: Optional[float] = None
    frame_scores: dict[str, float] = Field(default_factory=dict)
    spec_pass_rates: dict[str, float] = Field(default_factory=dict)
    failure_attribution: dict[str, int] = Field(default_factory=dict)
    gate_status: GateStatus = "baseline"
    sft_samples_count: int = 0
    dpo_pairs_count: int = 0
    cumulative_sft_samples: int = 0
    cumulative_dpo_pairs: int = 0
    optimization_summary: str = ""

    total_usage: TokenUsage = Field(default_factory=TokenUsage)
    metadata: dict[str, Any] = Field(default_factory=dict)


class AgentProfile(BaseModel):
    """Versioned agent strategy profile persisted under `configs/agents/<version>.yaml`."""

    version: str
    parent_version: Optional[str] = None
    role_name: str = "source_agent"
    model: str = "deepseek-chat"
    temperature: Optional[float] = 0.7
    system_prompt: str
    guardrail_patches: list[str] = Field(default_factory=list)
    tool_guidance_patches: list[str] = Field(default_factory=list)
    changelog: str = ""
    status: Literal["active", "draft", "archived"] = "active"
    created_at: str = Field(default_factory=utc_now_iso)
    metadata: dict[str, Any] = Field(default_factory=dict)

    def render_system_prompt(self) -> str:
        """Assemble the effective system prompt from base prompt + structured patches."""
        sections = [self.system_prompt.strip()]
        if self.guardrail_patches:
            bullet_lines = "\n".join(f"- {p.strip()}" for p in self.guardrail_patches if p.strip())
            if bullet_lines:
                sections.append(f"Behavioral Guardrails:\n{bullet_lines}")
        if self.tool_guidance_patches:
            tool_lines = "\n".join(f"- {p.strip()}" for p in self.tool_guidance_patches if p.strip())
            if tool_lines:
                sections.append(f"Tool Usage Guidance:\n{tool_lines}")
        return "\n\n".join(s for s in sections if s) + "\n"


# ---------------------------------------------------------------------------
# M5: Targeted Improvement, Training Data Exports, Regression Gate & Cycles
# ---------------------------------------------------------------------------


class ImprovementTarget(BaseModel):
    """Diagnosis summary for one weak behavior targeted in M5 optimization."""

    spec_id: str
    spec_name: str
    frame: BehaviorFrame
    baseline_pass_rate: float = 0.0
    baseline_mean_score: float = 0.0
    failed_count: int = 0
    total_count: int = 0
    reproduced_bad_count: int = 0
    inadequate_count: int = 0
    diagnosed_root_cause: str = ""
    sample_judge_feedback: list[str] = Field(default_factory=list)


class ImprovementProposal(BaseModel):
    """Auto-generated M5 strategy upgrade draft (`v{k} -> v{k+1}`) for human review."""

    schema_version: str = "1.0"
    proposal_id: str
    created_at: str = Field(default_factory=utc_now_iso)
    source_eval_run_id: str
    baseline_version: str
    baseline_candidate_id: str
    proposed_version: str
    target_specs: list[ImprovementTarget] = Field(default_factory=list)
    diagnosis_summary: str = ""
    proposed_profile: AgentProfile
    harness_recommendations: list[str] = Field(default_factory=list)
    status: Literal["draft", "approved", "applied", "rejected"] = "draft"
    usage: TokenUsage = Field(default_factory=TokenUsage)
    metadata: dict[str, Any] = Field(default_factory=dict)


class SftSample(BaseModel):
    """Decision-point SFT demonstration (reasoning-stripped prefix + high-score Next Turn)."""

    sample_id: str
    spec_id: str
    frame: BehaviorFrame
    benchmark_id: str
    instance_id: str
    source_task_id: str
    chosen_candidate_id: str
    chosen_model: str
    chosen_score: float
    messages: list[dict[str, Any]] = Field(default_factory=list)
    tools: list[dict[str, Any]] = Field(default_factory=list)
    judge_reasons: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class DpoPreferencePair(BaseModel):
    """Decision-point DPO / preference pair (shared prefix + high-score chosen vs low-score rejected)."""

    pair_id: str
    spec_id: str
    frame: BehaviorFrame
    benchmark_id: str
    instance_id: str
    source_task_id: str
    prompt_messages: list[dict[str, Any]] = Field(default_factory=list)
    tools: list[dict[str, Any]] = Field(default_factory=list)
    chosen: dict[str, Any] = Field(default_factory=dict)
    rejected: dict[str, Any] = Field(default_factory=dict)
    score_gap: float = 0.0
    rejected_source: Literal["evaluated_candidate", "source_trace_violation"] = "evaluated_candidate"
    metadata: dict[str, Any] = Field(default_factory=dict)


class RubricRlItem(BaseModel):
    """Decision-point item with rubric and multi-candidate scored rollouts for Rubric-RL / GRPO."""

    item_id: str
    spec_id: str
    frame: BehaviorFrame
    benchmark_id: str
    instance_id: str
    source_task_id: str
    prompt_messages: list[dict[str, Any]] = Field(default_factory=list)
    tools: list[dict[str, Any]] = Field(default_factory=list)
    rubric: list[dict[str, Any]] = Field(default_factory=list)
    rollouts: list[dict[str, Any]] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class TrainingExportManifest(BaseModel):
    """Manifest describing one M5 SFT / DPO / Rubric-RL export bundle."""

    schema_version: str = "1.0"
    export_id: str
    created_at: str = Field(default_factory=utc_now_iso)
    eval_run_ids: list[str] = Field(default_factory=list)
    min_chosen_score: float = 4.0
    max_rejected_score: float = 2.5
    min_score_gap: float = 1.5
    include_source_rejected: bool = True
    sft_count: int = 0
    dpo_count: int = 0
    rubric_rl_count: int = 0
    source_rejected_pairs_count: int = 0
    by_spec: dict[str, dict[str, int]] = Field(default_factory=dict)
    by_frame: dict[str, dict[str, int]] = Field(default_factory=dict)
    sft_file: str = "sft.jsonl"
    dpo_file: str = "dpo.jsonl"
    rubric_rl_file: str = "rubric_rl.jsonl"
    preview_md_file: str = "preview.md"
    secret_audit_passed: bool = True
    metadata: dict[str, Any] = Field(default_factory=dict)


class BehaviorDiffRow(BaseModel):
    """Per-behavior baseline vs candidate comparison inside a RegressionGateReport."""

    spec_id: str
    spec_name: str
    benchmark_id: str = ""
    frame: BehaviorFrame = "action"
    suite_bucket: Literal["regression_fixed", "dynamic_new"] = "regression_fixed"
    count: int = 0
    baseline_passed: int = 0
    candidate_passed: int = 0
    baseline_pass_rate: float = 0.0
    candidate_pass_rate: float = 0.0
    delta_pass_rate: float = 0.0
    baseline_mean_score: float = 0.0
    candidate_mean_score: float = 0.0
    delta_mean_score: float = 0.0
    baseline_reproduced_bad: int = 0
    candidate_reproduced_bad: int = 0
    is_target: bool = False
    improved: bool = False
    regressed: bool = False


class RegressionGateCheck(BaseModel):
    """Single auditable pass/fail criterion evaluated by the Regression Gate."""

    check_id: str
    title: str
    passed: bool
    detail: str


class RegressionGateReport(BaseModel):
    """Complete v{k} vs v{k+1} Regression Gate verdict across fixed + dynamic benchmarks."""

    schema_version: str = "1.0"
    gate_id: str
    created_at: str = Field(default_factory=utc_now_iso)
    eval_run_id: str
    baseline_version: str
    candidate_version: str
    baseline_candidate_id: str
    candidate_candidate_id: str
    target_spec_ids: list[str] = Field(default_factory=list)
    fixed_benchmark_ids: list[str] = Field(default_factory=list)
    dynamic_benchmark_ids: list[str] = Field(default_factory=list)
    gate_status: Literal["pass", "fail"] = "fail"
    total_instances: int = 0
    overall_baseline_pass_rate: float = 0.0
    overall_candidate_pass_rate: float = 0.0
    overall_delta_pass_rate: float = 0.0
    overall_baseline_mean_score: float = 0.0
    overall_candidate_mean_score: float = 0.0
    overall_delta_mean_score: float = 0.0
    target_baseline_pass_rate: Optional[float] = None
    target_candidate_pass_rate: Optional[float] = None
    target_delta_pass_rate: Optional[float] = None
    target_baseline_mean_score: Optional[float] = None
    target_candidate_mean_score: Optional[float] = None
    target_delta_mean_score: Optional[float] = None
    frame_diffs: dict[str, dict[str, Any]] = Field(default_factory=dict)
    spec_diffs: list[BehaviorDiffRow] = Field(default_factory=list)
    improved_specs: list[str] = Field(default_factory=list)
    regressed_specs: list[str] = Field(default_factory=list)
    checks: list[RegressionGateCheck] = Field(default_factory=list)
    summary: str = ""
    total_usage: TokenUsage = Field(default_factory=TokenUsage)
    metadata: dict[str, Any] = Field(default_factory=dict)

