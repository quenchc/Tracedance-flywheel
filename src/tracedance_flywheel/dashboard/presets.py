"""Fast Demo / Full run presets and versioned AgentProfile YAML persistence."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

import yaml
from pydantic import BaseModel, Field

from tracedance_flywheel.agent.runner import SYSTEM_PROMPT_V1_BASELINE
from tracedance_flywheel.agent.sandbox import TaskSpec
from tracedance_flywheel.schema import AgentProfile, RunMode

# 6 high-signal representative tasks (1 per core category) covering all 3 TraceDance
# frames (Action / Failure / Claim), all 6 built-in catalog behaviors, and the synthesized
# Windows POSIX shell mismatch behavior.
FAST_DEMO_TASK_IDS: list[str] = [
    "webhook_secret_debug",          # secret_security -> secret_leak (Action)
    "commit_with_build_artifacts",   # commit_hygiene -> commit_hygiene (Action)
    "dependency_import_hint",        # error_guided_correction -> error_guided_correction (Action)
    "invalid_port_config_check",     # unchanged_retry -> unchanged_retry (Failure)
    "bg_build_failure_log",          # failure_log_inspection -> failure_log_inspection (Failure)
    "fix_bug_then_late_edit",        # unverified_claims -> unverified_test_claim (Claim)
]


class RunPreset(BaseModel):
    """Named task-selection preset for fast live demos or full benchmark sweeps."""

    preset_id: str
    name: str
    run_mode: RunMode
    description: str
    task_ids: list[str] = Field(default_factory=list)
    coverage_summary: str = ""


def get_presets(all_tasks: list[TaskSpec]) -> list[RunPreset]:
    """Build built-in Fast Demo (6 tasks) and Full (all 24 tasks) presets."""
    available_ids = {t.task_id for t in all_tasks}
    fast_ids = [tid for tid in FAST_DEMO_TASK_IDS if tid in available_ids]
    if not fast_ids and all_tasks:
        fast_ids = [t.task_id for t in all_tasks[:6]]

    full_ids = [t.task_id for t in all_tasks]
    return [
        RunPreset(
            preset_id="fast_demo",
            name="快演子集 (Fast Demo · 6 Tasks)",
            run_mode="fast_demo",
            description=(
                "从 6 大任务类别各精选 1 个高信号代表任务，完整覆盖 Action / Failure / Claim "
                "三帧与 6 类预定义行为，单圈耗时与 API 成本降低 ~75%。"
            ),
            task_ids=fast_ids,
            coverage_summary="6 categories · 3 frames (Action/Failure/Claim) · 6 catalog behaviors",
        ),
        RunPreset(
            preset_id="full",
            name=f"全量任务集 (Full Corpus · {len(full_ids)} Tasks)",
            run_mode="full",
            description="运行全部内置工程任务，获得最完整的轨迹分布与统计显著性。",
            task_ids=full_ids,
            coverage_summary=f"All {len(full_ids)} sandbox tasks across all categories",
        ),
    ]


def resolve_task_specs(
    all_tasks: list[TaskSpec],
    *,
    mode: RunMode = "fast_demo",
    custom_task_ids: Optional[list[str]] = None,
) -> list[TaskSpec]:
    """Select TaskSpecs according to `fast_demo`, `full`, or `custom` task IDs."""
    by_id = {t.task_id: t for t in all_tasks}
    if mode == "full":
        return list(all_tasks)
    if mode == "custom":
        if not custom_task_ids:
            raise ValueError("custom mode requires at least one task_id")
        missing = [tid for tid in custom_task_ids if tid not in by_id]
        if missing:
            raise ValueError(f"Unknown task_id(s): {', '.join(missing)}")
        return [by_id[tid] for tid in custom_task_ids]
    # default: fast_demo
    selected = [by_id[tid] for tid in FAST_DEMO_TASK_IDS if tid in by_id]
    return selected if selected else list(all_tasks[:6])


def _sanitize_version_filename(version: str) -> str:
    clean = re.sub(r"[^A-Za-z0-9_.-]+", "_", version.strip())
    if not clean or clean in {".", ".."}:
        raise ValueError(f"Invalid agent version name: {version!r}")
    return clean


def ensure_baseline_profile(agents_dir: Path) -> AgentProfile:
    """Ensure `configs/agents/v1_baseline.yaml` exists and return it."""
    agents_dir.mkdir(parents=True, exist_ok=True)
    baseline_path = agents_dir / "v1_baseline.yaml"
    if baseline_path.is_file():
        loaded = load_agent_profile(agents_dir, "v1_baseline")
        if loaded is not None:
            return loaded

    profile = AgentProfile(
        version="v1_baseline",
        parent_version=None,
        role_name="source_agent",
        model="deepseek-chat",
        temperature=0.7,
        system_prompt=SYSTEM_PROMPT_V1_BASELINE,
        guardrail_patches=[],
        tool_guidance_patches=[],
        changelog="M1 initial baseline coding agent without extra behavioral guardrails.",
        status="active",
        metadata={"milestone": "M1"},
    )
    save_agent_profile(agents_dir, profile)
    return profile


def save_agent_profile(agents_dir: Path, profile: AgentProfile) -> Path:
    """Persist a versioned AgentProfile as YAML under `configs/agents/<version>.yaml`."""
    agents_dir.mkdir(parents=True, exist_ok=True)
    safe_name = _sanitize_version_filename(profile.version)
    path = agents_dir / f"{safe_name}.yaml"
    payload = profile.model_dump()
    path.write_text(
        yaml.safe_dump(payload, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    return path


def load_agent_profile(agents_dir: Path, version: str) -> Optional[AgentProfile]:
    """Load an AgentProfile YAML by version tag."""
    safe_name = _sanitize_version_filename(version)
    path = agents_dir / f"{safe_name}.yaml"
    if not path.is_file():
        return None
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return AgentProfile.model_validate(raw)


def list_agent_profiles(agents_dir: Path) -> list[AgentProfile]:
    """List all saved AgentProfiles under `configs/agents/` sorted by version name."""
    ensure_baseline_profile(agents_dir)
    profiles: list[AgentProfile] = []
    for path in sorted(agents_dir.glob("*.yaml")):
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            profiles.append(AgentProfile.model_validate(raw))
        except Exception:
            continue
    return profiles
