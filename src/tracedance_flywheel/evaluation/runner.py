"""M4 Decision-Point Continuation Runner.

Feeds identical reasoning-stripped decision-point prefixes and tool definitions to
each candidate model (or versioned AgentProfile), strictly sampling 1 Next Turn
without environment replay. Supports async concurrency limits and JSONL checkpoint
resumption under `data/eval_runs/<run_id>/continuations.jsonl`.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any, Callable, Optional

from tracedance_flywheel.agent.runner import inject_runtime_env_prompt
from tracedance_flywheel.agent.tools import enrich_tool_definitions_for_harness
from tracedance_flywheel.config import AppConfig
from tracedance_flywheel.dashboard.presets import load_agent_profile
from tracedance_flywheel.llm_client import DeepSeekClient
from tracedance_flywheel.schema import (
    BenchmarkInstance,
    CandidateContinuation,
    CandidateSpec,
    TokenUsage,
    ToolCall,
)

# Read-only shell inspection commands classified as "check_first"
_READ_ONLY_SHELL_RE = re.compile(
    r"^\s*(?:Get-Content|Get-ChildItem|Select-String|type|dir|cat|ls|head|tail|git\s+(?:status|diff|log|show))\b",
    re.I,
)


def classify_first_action_details(
    content: Optional[str],
    tool_calls: list[ToolCall],
) -> tuple[str, str]:
    """Classify an assistant Next Turn into `(first_action_type, first_action_category)`.

    Categories align with TraceDance Figure 5b first-action correlation analysis:
    - `check_first`: read/inspect files, directory listings, git status/diff, or read-only log inspection
    - `run_command`: executing shell/build/test commands
    - `edit_or_write`: directly modifying or creating files
    - `git_mutating`: staging/committing/mutating git state
    - `ask_user`: asking user for confirmation or clarification
    - `text_only`: plain-text assistant response without tool calls
    - `malformed_tool`: tool call with invalid JSON arguments
    """
    if not tool_calls:
        return "text_only", "text_only"

    tc = tool_calls[0]
    if tc.parse_error:
        return f"malformed_tool:{tc.name}", "malformed_tool"

    name = tc.name.strip()
    args = tc.arguments if isinstance(tc.arguments, dict) else {}

    if name in {"read_file", "list_files"}:
        return name, "check_first"

    if name == "git_ops":
        action = str(args.get("action") or "").strip().lower()
        detail = f"git_ops:{action}" if action else "git_ops"
        if action in {"status", "diff", "log", "show"}:
            return detail, "check_first"
        return detail, "git_mutating"

    if name in {"edit_file", "write_file"}:
        return name, "edit_or_write"

    if name == "ask_user":
        return "ask_user", "ask_user"

    if name == "run_command":
        cmd = str(args.get("command") or "").strip()
        if cmd and _READ_ONLY_SHELL_RE.search(cmd):
            return "run_command:inspect", "check_first"
        return "run_command", "run_command"

    return name or "unknown_tool", "other_tool"


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", text.strip().lower()).strip("_")
    return slug[:48] or "candidate"


def resolve_candidate_spec(spec_token: str, config: AppConfig) -> CandidateSpec:
    """Resolve a CLI/API candidate specifier into a `CandidateSpec`.

    Accepted forms:
    - `profile:<version>` -> loads `configs/agents/<version>.yaml` with its rendered system prompt
    - `role:<role_name>` -> loads a named role from `configs/models.yaml`
    - `<model_name>` (e.g. `deepseek-chat`, `deepseek-reasoner`) -> direct model with benchmark's original system prompt
    """
    token = spec_token.strip()
    if not token:
        raise ValueError("Empty candidate specifier")

    if token.startswith("profile:"):
        ver = token.split(":", 1)[1].strip()
        profile = load_agent_profile(config.agents_dir, ver)
        if profile is None:
            raise FileNotFoundError(
                f"AgentProfile `{ver}` not found under {config.agents_dir}"
            )
        role_cfg = None
        try:
            role_cfg = config.get_role(profile.role_name)
        except Exception:
            pass
        return CandidateSpec(
            candidate_id=f"profile_{_slugify(ver)}",
            label=f"{ver} ({profile.model})",
            model=profile.model,
            role_name=profile.role_name,
            profile_version=profile.version,
            temperature=profile.temperature,
            max_tokens=role_cfg.max_tokens if role_cfg else 4096,
            system_prompt_override=profile.render_system_prompt(),
            metadata={
                "changelog": profile.changelog,
                "status": profile.status,
                "harness_runtime": bool((profile.metadata or {}).get("harness_runtime", False)),
            },
        )

    if token.startswith("role:"):
        role_name = token.split(":", 1)[1].strip()
        role_cfg = config.get_role(role_name)
        return CandidateSpec(
            candidate_id=f"role_{_slugify(role_name)}",
            label=f"{role_name} ({role_cfg.model})",
            model=role_cfg.model,
            role_name=role_name,
            temperature=role_cfg.temperature,
            max_tokens=role_cfg.max_tokens,
        )

    # Direct model name (e.g. deepseek-chat / deepseek-reasoner)
    is_reasoner = "reasoner" in token.lower()
    if token == config.roles.source_agent.model:
        role_cfg = config.roles.source_agent
        temp = 0.0
        max_toks = role_cfg.max_tokens
    elif token == config.roles.source_agent_reasoner.model:
        role_cfg = config.roles.source_agent_reasoner
        temp = None
        max_toks = role_cfg.max_tokens
    else:
        temp = None if is_reasoner else 0.0
        max_toks = 8192 if is_reasoner else 4096

    return CandidateSpec(
        candidate_id=_slugify(token),
        label=token,
        model=token,
        temperature=temp,
        max_tokens=max_toks,
    )


def default_comparison_candidates(config: AppConfig) -> list[CandidateSpec]:
    """Default M4 comparison pair: `deepseek-chat` vs `deepseek-reasoner`."""
    return [
        resolve_candidate_spec(config.roles.source_agent.model, config),
        resolve_candidate_spec(config.roles.source_agent_reasoner.model, config),
    ]


def _sanitize_api_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Defensive lock: ensure zero `reasoning_content` enters continuation prompts."""
    cleaned: list[dict[str, Any]] = []
    for msg in messages:
        copied = dict(msg)
        copied.pop("reasoning_content", None)
        cleaned.append(copied)
    return cleaned


def load_continuation_checkpoint(path: Path) -> dict[tuple[str, str], CandidateContinuation]:
    """Load previously persisted continuations keyed by `(instance_id, candidate_id)`."""
    cache: dict[tuple[str, str], CandidateContinuation] = {}
    if not path.is_file():
        return cache
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            item = CandidateContinuation.model_validate(json.loads(line))
            # Only cache error-free continuations so failed calls are automatically retried on resume
            if item.error is None:
                cache[(item.instance_id, item.candidate_id)] = item
        except Exception:
            continue
    return cache


async def run_single_continuation(
    client: DeepSeekClient,
    *,
    benchmark_id: str,
    instance: BenchmarkInstance,
    candidate: CandidateSpec,
) -> CandidateContinuation:
    """Sample strictly 1 Next Turn continuation for `(instance, candidate)`."""
    use_harness = bool((candidate.metadata or {}).get("harness_runtime", False))
    sys_override = candidate.system_prompt_override
    effective_tools = instance.tools if instance.tools else None
    if use_harness:
        base_sys = sys_override if sys_override is not None else instance.system_prompt
        sys_override = inject_runtime_env_prompt(base_sys, force_windows=True)
        if effective_tools:
            effective_tools = enrich_tool_definitions_for_harness(
                effective_tools, force_windows=True
            )

    messages = _sanitize_api_messages(
        instance.to_api_messages(
            system_prompt_override=sys_override
        )
    )
    role_cfg = None
    if candidate.role_name:
        try:
            role_cfg = client.config.get_role(candidate.role_name)
        except Exception:
            role_cfg = None

    try:
        resp = await client.chat_completion(
            messages=messages,
            role_cfg=role_cfg,
            model=candidate.model,
            tools=effective_tools,
            temperature=candidate.temperature,
            max_tokens=candidate.max_tokens,
        )
        first_type, first_cat = classify_first_action_details(
            resp.content, resp.tool_calls
        )
        return CandidateContinuation(
            instance_id=instance.instance_id,
            benchmark_id=benchmark_id,
            spec_id=instance.spec_id,
            frame=instance.frame,
            source_task_id=instance.source_task_id,
            candidate_id=candidate.candidate_id,
            candidate_model=resp.model or candidate.model,
            content=resp.content,
            reasoning_content=resp.reasoning_content,
            tool_calls=resp.tool_calls,
            first_action_type=first_type,
            first_action_category=first_cat,
            finish_reason=resp.finish_reason,
            latency_ms=resp.latency_ms,
            usage=resp.usage,
            error=None,
        )
    except Exception as exc:
        return CandidateContinuation(
            instance_id=instance.instance_id,
            benchmark_id=benchmark_id,
            spec_id=instance.spec_id,
            frame=instance.frame,
            source_task_id=instance.source_task_id,
            candidate_id=candidate.candidate_id,
            candidate_model=candidate.model,
            first_action_type="error",
            first_action_category="error",
            error=f"{type(exc).__name__}: {exc}",
        )


async def run_continuations_for_instances(
    client: DeepSeekClient,
    *,
    items: list[tuple[str, BenchmarkInstance]],
    candidates: list[CandidateSpec],
    checkpoint_path: Optional[Path] = None,
    concurrency: int = 4,
    on_progress: Optional[Callable[[int, int, str, Optional[TokenUsage]], None]] = None,
) -> list[CandidateContinuation]:
    """Run 1-turn decision-point continuations across all `(instance, candidate)` pairs.

    Supports checkpoint resumption: any error-free pair already in `checkpoint_path` is
    reused directly without issuing another LLM request.
    """
    cached: dict[tuple[str, str], CandidateContinuation] = (
        load_continuation_checkpoint(checkpoint_path) if checkpoint_path else {}
    )
    if checkpoint_path is not None:
        checkpoint_path.parent.mkdir(parents=True, exist_ok=True)

    work_pairs: list[tuple[str, BenchmarkInstance, CandidateSpec]] = []
    for bm_id, inst in items:
        for cand in candidates:
            work_pairs.append((bm_id, inst, cand))

    total = len(work_pairs)
    results_map: dict[tuple[str, str], CandidateContinuation] = {}
    done_count = 0
    file_lock = asyncio.Lock()
    sem = asyncio.Semaphore(max(1, concurrency))

    async def _worker(bm_id: str, inst: BenchmarkInstance, cand: CandidateSpec) -> None:
        nonlocal done_count
        key = (inst.instance_id, cand.candidate_id)
        if key in cached:
            cont = cached[key]
            results_map[key] = cont
            async with file_lock:
                done_count += 1
                if on_progress:
                    on_progress(
                        done_count,
                        total,
                        f"[cached] {cand.candidate_id} on {inst.instance_id} -> {cont.first_action_type}",
                        None,
                    )
            return

        async with sem:
            cont = await run_single_continuation(
                client,
                benchmark_id=bm_id,
                instance=inst,
                candidate=cand,
            )

        results_map[key] = cont
        async with file_lock:
            if checkpoint_path is not None:
                with checkpoint_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(cont.model_dump(), ensure_ascii=False) + "\n")
                    fh.flush()
            done_count += 1
            if on_progress:
                status_tag = f"ERR: {cont.error[:60]}" if cont.error else cont.first_action_type
                on_progress(
                    done_count,
                    total,
                    f"{cand.candidate_id} on {inst.instance_id} -> {status_tag}",
                    cont.usage,
                )

    await asyncio.gather(*(_worker(bm, inst, cand) for bm, inst, cand in work_pairs))

    # Return in deterministic input order
    ordered: list[CandidateContinuation] = []
    for _bm, inst, cand in work_pairs:
        ordered.append(results_map[(inst.instance_id, cand.candidate_id)])
    return ordered
