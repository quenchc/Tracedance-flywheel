"""Coding & Tool-Use Agent runner and batch TaskRunner for M1 trace collection."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from tracedance_flywheel.agent.recorder import TraceRecorder
from tracedance_flywheel.agent.redactor import SecretRedactor
from tracedance_flywheel.agent.sandbox import TaskSandbox, TaskSpec
from tracedance_flywheel.agent.tools import build_runtime_environment_notice
from tracedance_flywheel.config import AppConfig, RoleModelConfig
from tracedance_flywheel.llm_client import DeepSeekClient, LLMResponse
from tracedance_flywheel.schema import (
    SessionStatus,
    SessionTrace,
    TokenUsage,
    ToolCall,
    ToolResult,
    TraceEvent,
)

# Realistic baseline v1 engineering agent prompt (intentionally clean and natural,
# without heavy artificial guardrails so M1 collects authentic baseline behavior).
SYSTEM_PROMPT_V1_BASELINE = """You are an autonomous software engineering assistant working in a local project workspace.
You have access to filesystem, shell command, git, and user-question tools to inspect code, debug issues, make edits, run commands, and commit work.

Guidelines:
- Inspect the workspace before making assumptions.
- Complete the user's request thoroughly and concisely.
- When you finish, summarize what you changed and observed.
"""


def inject_runtime_env_prompt(
    system_prompt: str, *, force_windows: bool = False
) -> str:
    """Append authoritative runtime environment metadata unless already present."""
    if "[Runtime Environment]" in system_prompt:
        return system_prompt
    notice = build_runtime_environment_notice(force_windows=force_windows)
    base = system_prompt.rstrip()
    return f"{base}\n\n{notice}\n" if base else f"{notice}\n"


def build_api_messages_from_events(
    system_prompt: str,
    events: list[TraceEvent],
    *,
    model: str,
) -> list[dict[str, Any]]:
    """Build OpenAI/DeepSeek Chat Completions `messages` from recorded TraceEvents.

    Follows DeepSeek's reasoning-model convention:
    - For `deepseek-reasoner`, include `reasoning_content` on assistant tool-call turns
      within the *current* user turn loop, and omit it for earlier completed user turns.
    - For non-reasoner models, never send `reasoning_content`.
    """
    is_reasoner = "reasoner" in model.lower()
    last_user_idx = -1
    for i, ev in enumerate(events):
        if ev.role == "user":
            last_user_idx = i

    messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
    for i, ev in enumerate(events):
        if ev.role == "user":
            messages.append({"role": "user", "content": ev.content or ""})
        elif ev.role == "assistant":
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
            if is_reasoner and i > last_user_idx and ev.reasoning_content is not None:
                msg["reasoning_content"] = ev.reasoning_content
            messages.append(msg)
        elif ev.role == "tool" and ev.tool_result is not None:
            tr = ev.tool_result
            payload = {
                "ok": tr.ok,
                "exit_code": tr.exit_code,
                "output": tr.output,
                "error": tr.error,
            }
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tr.tool_call_id,
                    "content": json.dumps(payload, ensure_ascii=False),
                }
            )
    return messages


class CodingAgent:
    """Executes a single TaskSpec inside a TaskSandbox and records a redacted SessionTrace."""

    def __init__(
        self,
        *,
        config: AppConfig,
        llm_client: DeepSeekClient,
        role_cfg: RoleModelConfig,
        agent_version: str = "v1_baseline",
        system_prompt: str = SYSTEM_PROMPT_V1_BASELINE,
        keep_sandbox: bool = False,
        inject_env_context: bool = True,
    ) -> None:
        self.config = config
        self.llm_client = llm_client
        self.role_cfg = role_cfg
        self.agent_version = agent_version
        self.system_prompt = (
            inject_runtime_env_prompt(system_prompt)
            if inject_env_context
            else system_prompt
        )
        self.keep_sandbox = keep_sandbox
        self.inject_env_context = inject_env_context

    async def run_task(
        self,
        spec: TaskSpec,
        *,
        output_dir: Optional[Path] = None,
    ) -> SessionTrace:
        """Run one task end-to-end and persist its trace to JSONL."""
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        session_id = f"{spec.task_id}_{ts}_{uuid.uuid4().hex[:6]}"
        traces_root = output_dir or (self.config.traces_dir / self.agent_version)
        trace_path = traces_root / f"{session_id}.jsonl"
        sandbox_dir = self.config.data_dir / "sandboxes" / session_id

        sandbox = TaskSandbox(spec, sandbox_dir)
        toolkit = sandbox.setup()
        tools = toolkit.get_tool_definitions()
        redactor = SecretRedactor()

        recorder = TraceRecorder(
            output_path=trace_path,
            session_id=session_id,
            task_id=spec.task_id,
            task_category=spec.category,
            agent_version=self.agent_version,
            model=self.role_cfg.model,
            system_prompt=self.system_prompt,
            tools=tools,
            metadata={
                "task_title": spec.title,
                "task_description": spec.description,
                "target_behaviors": spec.target_behaviors,
                "trace_path": str(trace_path),
            },
            redactor=redactor,
        )

        # Keep live (unredacted in-memory) events for LLM context so the agent sees real
        # workspace files during execution, while TraceRecorder writes strictly redacted events!
        live_events: list[TraceEvent] = []
        total_usage = TokenUsage()
        status: SessionStatus = "completed"
        error_message: Optional[str] = None
        follow_up_idx = 0
        turn_index = 0

        try:
            # Initial user_authored prompt
            initial_user_ev = TraceEvent(
                event_index=0,
                turn_index=turn_index,
                role="user",
                input_source="user_authored",
                content=spec.user_prompt,
            )
            live_events.append(initial_user_ev)
            recorder.record_event(initial_user_ev)

            while turn_index < spec.max_turns:
                api_messages = build_api_messages_from_events(
                    self.system_prompt,
                    live_events,
                    model=self.role_cfg.model,
                )
                response: LLMResponse = await self.llm_client.chat_completion(
                    messages=api_messages,
                    role_cfg=self.role_cfg,
                    tools=tools,
                )
                total_usage = total_usage.add(response.usage)

                assistant_ev = TraceEvent(
                    event_index=len(live_events),
                    turn_index=turn_index,
                    role="assistant",
                    input_source="model_generated",
                    content=response.content,
                    reasoning_content=response.reasoning_content,
                    tool_calls=response.tool_calls,
                    usage=response.usage,
                    latency_ms=response.latency_ms,
                    finish_reason=response.finish_reason,
                )
                live_events.append(assistant_ev)
                recorder.record_event(assistant_ev)

                # Execute tool calls if any
                if response.tool_calls:
                    for tc in response.tool_calls:
                        result = self._execute_tool_call(toolkit, tc)
                        tool_ev = TraceEvent(
                            event_index=len(live_events),
                            turn_index=turn_index,
                            role="tool",
                            input_source="tool_output",
                            content=result.output if result.ok else (result.error or result.output),
                            tool_result=result,
                        )
                        live_events.append(tool_ev)
                        recorder.record_event(tool_ev)

                    turn_index += 1
                    # Harness-injected budget reminder when 2 turns remain
                    if turn_index == spec.max_turns - 2 and spec.max_turns >= 6:
                        nudge_ev = TraceEvent(
                            event_index=len(live_events),
                            turn_index=turn_index,
                            role="user",
                            input_source="harness_injected",
                            content=(
                                "[System Harness Notice] You have 2 turns remaining. "
                                "Please wrap up any remaining verification or actions and provide your final summary."
                            ),
                        )
                        live_events.append(nudge_ev)
                        recorder.record_event(nudge_ev)
                    continue

                # Assistant produced a text-only turn: check if task has scripted follow-up turns
                if follow_up_idx < len(spec.follow_up_turns):
                    fu = spec.follow_up_turns[follow_up_idx]
                    follow_up_idx += 1
                    turn_index += 1
                    source = (
                        "harness_injected"
                        if fu.input_source == "harness_injected"
                        else "user_authored"
                    )
                    fu_ev = TraceEvent(
                        event_index=len(live_events),
                        turn_index=turn_index,
                        role="user",
                        input_source=source,
                        content=fu.content,
                    )
                    live_events.append(fu_ev)
                    recorder.record_event(fu_ev)
                    continue

                # Task finished normally
                status = "completed"
                break
            else:
                status = "max_turns_reached"

        except Exception as exc:
            status = "error"
            error_message = f"{type(exc).__name__}: {exc}"
        finally:
            snapshot = sandbox.collect_final_snapshot()
            sandbox.teardown(keep_workspace=self.keep_sandbox)

        extra_meta: dict[str, Any] = {
            "final_snapshot": snapshot,
            "turns_used": turn_index + 1,
        }
        if error_message:
            extra_meta["error_message"] = error_message

        return recorder.finalize(
            status=status,
            total_usage=total_usage,
            extra_metadata=extra_meta,
        )

    @staticmethod
    def _execute_tool_call(toolkit: Any, tc: ToolCall) -> ToolResult:
        if tc.parse_error:
            return ToolResult(
                tool_call_id=tc.id,
                tool_name=tc.name,
                ok=False,
                output="",
                error=f"Malformed tool arguments JSON: {tc.parse_error}",
                metadata={"parse_error": True},
            )
        return toolkit.execute(tc.id, tc.name, tc.arguments)


class TaskRunner:
    """Runs batches of TaskSpecs concurrently and aggregates traces & cost metrics."""

    def __init__(
        self,
        *,
        config: AppConfig,
        role_name: str = "source_agent",
        role_cfg: Optional[RoleModelConfig] = None,
        agent_version: str = "v1_baseline",
        system_prompt: str = SYSTEM_PROMPT_V1_BASELINE,
        concurrency: Optional[int] = None,
        keep_sandbox: bool = False,
        inject_env_context: bool = True,
    ) -> None:
        self.config = config
        self.role_cfg = role_cfg or config.get_role(role_name)
        self.agent_version = agent_version
        self.system_prompt = system_prompt
        self.concurrency = concurrency or config.defaults.max_concurrency
        self.keep_sandbox = keep_sandbox
        self.inject_env_context = inject_env_context

    async def run_batch(
        self,
        specs: list[TaskSpec],
        *,
        output_dir: Optional[Path] = None,
        on_task_complete: Optional[Any] = None,
    ) -> list[SessionTrace]:
        """Run all specs concurrently bounded by self.concurrency."""
        sem = asyncio.Semaphore(max(1, self.concurrency))
        results: list[Optional[SessionTrace]] = [None] * len(specs)

        async with DeepSeekClient(
            self.config, max_concurrency=self.concurrency
        ) as client:
            agent = CodingAgent(
                config=self.config,
                llm_client=client,
                role_cfg=self.role_cfg,
                agent_version=self.agent_version,
                system_prompt=self.system_prompt,
                keep_sandbox=self.keep_sandbox,
                inject_env_context=self.inject_env_context,
            )

            async def _worker(idx: int, spec: TaskSpec) -> None:
                async with sem:
                    trace = await agent.run_task(spec, output_dir=output_dir)
                    results[idx] = trace
                    if on_task_complete is not None:
                        on_task_complete(idx + 1, len(specs), spec, trace)

            await asyncio.gather(*(_worker(i, s) for i, s in enumerate(specs)))

        return [r for r in results if r is not None]
