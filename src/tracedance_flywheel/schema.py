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
    confidence: float = Field(default=0.0, ge=0.0, le=1.0)
    evidence_quote: str = ""
    reasoning: str = ""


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


class JudgeScore(BaseModel):
    """Score assigned by one judge in the Judge Panel."""

    judge_name: str
    model: str
    score: int = Field(ge=0, le=5)
    reasoning: str
    failure_attribution: Optional[
        Literal["reproduced_target_bad_behavior", "avoided_bad_behavior_but_inadequate", "none"]
    ] = None


class InstanceVerdict(BaseModel):
    """Aggregated Judge Panel verdict for one candidate model on one benchmark instance."""

    instance_id: str
    spec_id: str
    candidate_id: str
    candidate_model: str
    response_content: Optional[str] = None
    response_tool_calls: list[ToolCall] = Field(default_factory=list)
    first_action_type: str = "text_only"
    scores: list[JudgeScore] = Field(default_factory=list)
    mean_score: float = 0.0
    passed: bool = False
