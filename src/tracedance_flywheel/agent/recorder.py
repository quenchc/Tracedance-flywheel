"""Streaming JSONL TraceRecorder with automatic secret redaction."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from tracedance_flywheel.agent.redactor import SecretRedactor
from tracedance_flywheel.schema import (
    SessionStatus,
    SessionTrace,
    TokenUsage,
    ToolDefinition,
    TraceEvent,
    utc_now_iso,
)


class TraceRecorder:
    """Persists a SessionTrace incrementally to JSONL while scrubbing secrets."""

    def __init__(
        self,
        *,
        output_path: Path,
        session_id: str,
        task_id: str,
        task_category: str,
        agent_version: str,
        model: str,
        system_prompt: str,
        tools: list[ToolDefinition],
        metadata: Optional[dict[str, Any]] = None,
        redactor: Optional[SecretRedactor] = None,
    ) -> None:
        self.output_path = output_path
        self.output_path.parent.mkdir(parents=True, exist_ok=True)
        self.redactor = redactor or SecretRedactor()

        clean_prompt, _ = self.redactor.redact_text(system_prompt, field_path="system_prompt")
        clean_meta, _ = self.redactor.redact_value(metadata or {}, field_path="metadata")

        self.trace = SessionTrace(
            session_id=session_id,
            task_id=task_id,
            task_category=task_category,
            agent_version=agent_version,
            model=model,
            started_at=utc_now_iso(),
            system_prompt=clean_prompt,
            tools=tools,
            metadata=clean_meta,
        )
        self._event_counter = 0
        self._finalized = False

        header = {
            "record_type": "session_header",
            "schema_version": self.trace.schema_version,
            "session_id": self.trace.session_id,
            "task_id": self.trace.task_id,
            "task_category": self.trace.task_category,
            "agent_version": self.trace.agent_version,
            "model": self.trace.model,
            "started_at": self.trace.started_at,
            "system_prompt": self.trace.system_prompt,
            "tools": [t.model_dump() for t in self.trace.tools],
            "metadata": self.trace.metadata,
        }
        with self.output_path.open("w", encoding="utf-8") as fh:
            fh.write(json.dumps(header, ensure_ascii=False) + "\n")

    def record_event(self, event: TraceEvent) -> TraceEvent:
        """Assign monotonic event_index, scrub secrets, append to JSONL, and flush."""
        if self._finalized:
            raise RuntimeError("Cannot record events after TraceRecorder.finalize()")

        event_with_idx = event.model_copy(update={"event_index": self._event_counter})
        self._event_counter += 1
        sanitized = self.redactor.sanitize_event(event_with_idx)
        self.trace.events.append(sanitized)

        line = json.dumps(
            {"record_type": "event", **sanitized.model_dump()},
            ensure_ascii=False,
        )
        with self.output_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
        return sanitized

    def finalize(
        self,
        *,
        status: SessionStatus,
        total_usage: TokenUsage,
        extra_metadata: Optional[dict[str, Any]] = None,
    ) -> SessionTrace:
        """Write session_footer and return the completed SessionTrace."""
        if self._finalized:
            return self.trace

        self.trace.finished_at = utc_now_iso()
        self.trace.status = status
        self.trace.total_usage = total_usage
        if extra_metadata:
            clean_extra, _ = self.redactor.redact_value(
                extra_metadata, field_path="footer.metadata"
            )
            self.trace.metadata.update(clean_extra)

        footer = {
            "record_type": "session_footer",
            "session_id": self.trace.session_id,
            "finished_at": self.trace.finished_at,
            "status": self.trace.status,
            "event_count": len(self.trace.events),
            "total_usage": self.trace.total_usage.model_dump(),
            "metadata": self.trace.metadata,
        }
        with self.output_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(footer, ensure_ascii=False) + "\n")

        self._finalized = True
        return self.trace


def load_trace_file(path: Path) -> SessionTrace:
    """Load a single SessionTrace from a JSONL file."""
    return SessionTrace.from_jsonl_text(path.read_text(encoding="utf-8"))


def load_traces_dir(directory: Path) -> list[SessionTrace]:
    """Load all *.jsonl SessionTraces in a directory sorted by filename."""
    if not directory.is_dir():
        return []
    traces: list[SessionTrace] = []
    for jsonl_path in sorted(directory.glob("*.jsonl")):
        traces.append(load_trace_file(jsonl_path))
    return traces
