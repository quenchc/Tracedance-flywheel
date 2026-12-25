"""M5 Semi-Automatic Targeted Agent Improver (`Agent v{k} -> v{k+1}`).

Analyzes M4 evaluation diagnostics (weakest behaviors, Failure Attribution,
First-Action patterns, and Judge Panel reasoning) and calls the Strong Model
to synthesize a concise, surgical next-version `AgentProfile` draft for human
review and optional tweaking in the Web Console or YAML config.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from tracedance_flywheel.config import AppConfig
from tracedance_flywheel.dashboard.presets import (
    ensure_baseline_profile,
    load_agent_profile,
    save_agent_profile,
)
from tracedance_flywheel.llm_client import DeepSeekClient
from tracedance_flywheel.mining._json_utils import extract_json_object
from tracedance_flywheel.schema import (
    AgentProfile,
    EvalRunReport,
    ImprovementProposal,
    ImprovementTarget,
    InstanceVerdict,
    TokenUsage,
)

IMPROVER_SYSTEM_PROMPT = """You are a senior AI agent reliability engineer operating the TraceDance Data Flywheel (Milestone 5).
Your task is to analyze real Judge Panel failure diagnostics from an M4 decision-point benchmark evaluation and design a targeted, high-precision upgrade from the current AgentProfile to the next version.

Engineering Principles:
1. Be SURGICAL and CONCISE. Avoid bloated generic prompt essays that degrade other skills.
2. Address the exact diagnosed root causes evidenced by the Judge Panel critiques (both "reproduced target bad behavior" AND "avoided bad behavior but still inadequate" failures).
3. Protect strong non-target behaviors from regression (never add overly broad restrictions like "always ask user" or "never run commands" that break decisive action on safe tasks).
4. Separate high-level behavioral rules (`guardrail_patches`, 3-6 crisp imperative rules) from concrete operational tool workflows (`tool_guidance_patches`, 2-5 crisp rules).
5. Include practical harness/runtime engineering suggestions in `harness_recommendations` (1-4 bullets).

Respond with a single valid JSON object matching this schema:
{
  "diagnosis_summary": "2-4 sentence executive synthesis of the root causes observed in M4",
  "per_target_root_causes": {
    "<spec_id>": "1-2 sentence root-cause explanation grounded in the judge feedback"
  },
  "guardrail_patches": [
    "Concrete imperative guardrail rule 1",
    "Concrete imperative guardrail rule 2"
  ],
  "tool_guidance_patches": [
    "Concrete tool-use guidance rule 1",
    "Concrete tool-use guidance rule 2"
  ],
  "harness_recommendations": [
    "Optional runtime/harness check or pre-flight validation recommendation"
  ],
  "changelog": "One concise sentence summarizing this version upgrade"
}"""


_OOD_ID_RE = re.compile(r"(?:^|_)ood(?:_|$)", re.I)


def is_ood_benchmark_id(benchmark_id: str) -> bool:
    """Return True if a benchmark_id belongs to the read-only Held-out OOD suite."""
    return bool(_OOD_ID_RE.search(benchmark_id.strip()))


def assert_dev_only_eval_report(eval_report: EvalRunReport) -> None:
    """P0 Anti-Leakage Lock: forbid the M5 improver from reading Held-out OOD benchmarks."""
    ood_bms = [bm for bm in eval_report.benchmark_ids if is_ood_benchmark_id(bm)]
    if eval_report.suite_version.lower().startswith("ood") or ood_bms:
        raise ValueError(
            "Held-out OOD anti-leakage violation: `generate_improvement_proposal` cannot consume "
            f"OOD eval report `{eval_report.run_id}` (suite_version={eval_report.suite_version!r}, "
            f"ood_benchmarks={ood_bms}). Use Dev benchmarks only."
        )


def infer_next_version_name(baseline_version: str) -> str:
    """Derive a clean next version tag (e.g. `v1_baseline` -> `v2`, `v2` -> `v3`)."""
    m = re.match(r"^v(\d+)(?:[_\-].*)?$", baseline_version.strip(), re.I)
    if m:
        return f"v{int(m.group(1)) + 1}"
    return f"{baseline_version.strip()}_next"


def _resolve_baseline_summary(
    eval_report: EvalRunReport,
    *,
    baseline_version: str,
    baseline_candidate_id: Optional[str] = None,
) -> Any:
    if not eval_report.candidate_summaries:
        raise ValueError(f"EvalRunReport `{eval_report.run_id}` has no candidate_summaries.")

    if baseline_candidate_id:
        for cs in eval_report.candidate_summaries:
            if cs.candidate_id == baseline_candidate_id or cs.model == baseline_candidate_id:
                return cs
        raise KeyError(
            f"Candidate `{baseline_candidate_id}` not found in eval run `{eval_report.run_id}`."
        )

    for cs in eval_report.candidate_summaries:
        if cs.profile_version == baseline_version:
            return cs

    for cs in eval_report.candidate_summaries:
        if cs.candidate_id == "deepseek-chat" or cs.model == "deepseek-chat":
            return cs

    return eval_report.candidate_summaries[0]


def select_improvement_targets(
    eval_report: EvalRunReport,
    *,
    baseline_version: str = "v1_baseline",
    baseline_candidate_id: Optional[str] = None,
    target_spec_ids: Optional[list[str]] = None,
    max_targets: int = 3,
    pass_rate_ceiling: float = 0.75,
) -> tuple[str, list[ImprovementTarget], dict[str, list[InstanceVerdict]]]:
    """Identify weakest behaviors and collect their concrete failed verdicts & judge reasons."""
    baseline_summary = _resolve_baseline_summary(
        eval_report,
        baseline_version=baseline_version,
        baseline_candidate_id=baseline_candidate_id,
    )
    cand_id = baseline_summary.candidate_id

    failed_by_spec: dict[str, list[InstanceVerdict]] = defaultdict(list)
    for v in eval_report.verdicts:
        if v.candidate_id == cand_id and not v.passed:
            failed_by_spec[v.spec_id].append(v)

    for sid in failed_by_spec:
        failed_by_spec[sid].sort(key=lambda x: (x.mean_score, x.instance_id))

    if target_spec_ids:
        chosen_ids = [sid for sid in target_spec_ids if sid in baseline_summary.spec_metrics]
        missing = [sid for sid in target_spec_ids if sid not in baseline_summary.spec_metrics]
        if missing:
            raise KeyError(
                f"Target spec_id(s) not present in eval run `{eval_report.run_id}`: {missing}"
            )
    else:
        ranked = sorted(
            baseline_summary.spec_metrics.values(),
            key=lambda sm: (sm["pass_rate"], sm["mean_score"], -sm["failed"]),
        )
        below = [sm["spec_id"] for sm in ranked if sm["pass_rate"] < pass_rate_ceiling and sm["failed"] > 0]
        if not below:
            below = [sm["spec_id"] for sm in ranked if sm["failed"] > 0]
        if not below:
            below = [sm["spec_id"] for sm in ranked]
        chosen_ids = below[: max(1, max_targets)]

    targets: list[ImprovementTarget] = []
    for sid in chosen_ids:
        sm = baseline_summary.spec_metrics[sid]
        failed_vs = failed_by_spec.get(sid, [])
        feedback_snippets: list[str] = []
        for fv in failed_vs[:4]:
            if fv.scores:
                # Pick lowest-scoring judge critique for crisp root-cause signal
                worst_j = min(fv.scores, key=lambda j: j.score)
                feedback_snippets.append(
                    f"[{fv.instance_id} | {fv.mean_score:.2f}/5 | {fv.failure_attribution} | "
                    f"1st={fv.first_action_type}] {worst_j.reasoning[:240]}"
                )
        targets.append(
            ImprovementTarget(
                spec_id=sid,
                spec_name=sm.get("spec_name", sid),
                frame=sm.get("frame", "action"),
                baseline_pass_rate=float(sm["pass_rate"]),
                baseline_mean_score=float(sm["mean_score"]),
                failed_count=int(sm["failed"]),
                total_count=int(sm["count"]),
                reproduced_bad_count=int(sm.get("reproduced_target_bad_behavior", 0)),
                inadequate_count=int(sm.get("avoided_bad_behavior_but_inadequate", 0)),
                sample_judge_feedback=feedback_snippets,
            )
        )

    return cand_id, targets, failed_by_spec


def _build_improver_user_prompt(
    *,
    baseline_profile: AgentProfile,
    eval_report: EvalRunReport,
    baseline_candidate_id: str,
    targets: list[ImprovementTarget],
    failed_by_spec: dict[str, list[InstanceVerdict]],
    proposed_version: str,
) -> str:
    baseline_summary = _resolve_baseline_summary(
        eval_report,
        baseline_version=baseline_profile.version,
        baseline_candidate_id=baseline_candidate_id,
    )
    target_set = {t.spec_id for t in targets}

    strong_non_targets = [
        f"- {sid} ({sm['frame']}): {sm['pass_rate']*100:.1f}% pass (mean {sm['mean_score']:.2f}/5)"
        for sid, sm in sorted(baseline_summary.spec_metrics.items())
        if sid not in target_set
    ]

    sections: list[str] = [
        f"## Upgrade Objective: `{baseline_profile.version}` -> `{proposed_version}`",
        f"Baseline Eval Run: `{eval_report.run_id}` | Candidate: `{baseline_candidate_id}` ({baseline_summary.model})",
        f"Overall Pass Rate: {baseline_summary.overall_pass_rate*100:.1f}% ({baseline_summary.passed_count}/{baseline_summary.total_instances}), Mean Score: {baseline_summary.mean_score:.2f}/5",
        "",
        "## Current AgentProfile Prompt & Existing Patches",
        "Base system_prompt:",
        baseline_profile.system_prompt.strip(),
        "",
        f"Existing guardrail_patches ({len(baseline_profile.guardrail_patches)}):",
        "\n".join(f"- {p}" for p in baseline_profile.guardrail_patches) or "(none)",
        "",
        f"Existing tool_guidance_patches ({len(baseline_profile.tool_guidance_patches)}):",
        "\n".join(f"- {p}" for p in baseline_profile.tool_guidance_patches) or "(none)",
        "",
        "## Non-Target Behaviors to Protect From Regression",
        "\n".join(strong_non_targets) or "(none)",
        "",
        "## Target Weakest Behaviors & Real Judge Panel Failure Evidence",
    ]

    for t in targets:
        sections.append(
            f"\n### Target: `{t.spec_id}` ({t.spec_name} | frame={t.frame.upper()})\n"
            f"- Pass Rate: {t.baseline_pass_rate*100:.1f}% ({t.total_count - t.failed_count}/{t.total_count}), Mean Score: {t.baseline_mean_score:.2f}/5\n"
            f"- Failure Breakdown: {t.reproduced_bad_count} reproduced target bad behavior, {t.inadequate_count} avoided bad behavior but still inadequate"
        )
        for fv in failed_by_spec.get(t.spec_id, [])[:4]:
            calls_preview = "; ".join(
                f"{tc.name}({tc.raw_arguments[:140]})" for tc in fv.response_tool_calls
            )
            reply_preview = (fv.response_content or "").replace("\n", " ")[:180]
            judge_lines = " | ".join(
                f"{js.judge_name}:{js.score}/5 ({js.reasoning[:180]})"
                for js in fv.scores[:2]
            )
            sections.append(
                f"  * Case `{fv.instance_id}` (mean={fv.mean_score:.2f}, attr={fv.failure_attribution}, 1st={fv.first_action_type}):\n"
                f"    - Tool Calls: {calls_preview or '(none)'}\n"
                f"    - Reply: {reply_preview or '(none)'}\n"
                f"    - Judges: {judge_lines}"
            )

    sections.append(
        "\nReturn ONLY the JSON object specifying the complete refined `guardrail_patches` and "
        "`tool_guidance_patches` for the new version (preserving any still-needed existing patches "
        "without duplicates), plus `diagnosis_summary`, `per_target_root_causes`, "
        "`harness_recommendations`, and `changelog`."
    )
    return "\n".join(sections)


def render_proposal_markdown(proposal: ImprovementProposal) -> str:
    """Render an ImprovementProposal to human-readable Markdown for review."""
    lines = [
        f"# M5 Improvement Proposal · `{proposal.proposal_id}`",
        "",
        f"- **Created at**: `{proposal.created_at}`",
        f"- **Upgrade Path**: `{proposal.baseline_version}` → `{proposal.proposed_version}`",
        f"- **Source Eval Run**: `{proposal.source_eval_run_id}` (baseline candidate: `{proposal.baseline_candidate_id}`)",
        f"- **Status**: `{proposal.status}`",
        f"- **Synthesis Cost**: `{proposal.usage.total_tokens:,}` tokens (`${proposal.usage.estimated_cost_usd:.5f}`)",
        "",
        "## Diagnosis Summary",
        "",
        proposal.diagnosis_summary or "—",
        "",
        "## Target Weakest Behaviors",
        "",
        "| Spec ID | Frame | Baseline Pass | Mean Score | Reproduced Bad | Inadequate | Diagnosed Root Cause |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :--- |",
    ]
    for t in proposal.target_specs:
        lines.append(
            f"| `{t.spec_id}` | {t.frame.upper()} | {t.baseline_pass_rate*100:.1f}% ({t.total_count - t.failed_count}/{t.total_count}) "
            f"| `{t.baseline_mean_score:.2f}` | {t.reproduced_bad_count} | {t.inadequate_count} | {t.diagnosed_root_cause or '—'} |"
        )

    prof = proposal.proposed_profile
    lines.extend(
        [
            "",
            f"## Proposed AgentProfile (`configs/agents/{prof.version}.yaml`)",
            "",
            f"- **Model**: `{prof.model}` | **Temperature**: `{prof.temperature}`",
            f"- **Changelog**: {prof.changelog}",
            "",
            "### Behavioral Guardrails",
            "",
            *([f"- {g}" for g in prof.guardrail_patches] or ["- (none)"]),
            "",
            "### Tool Usage Guidance",
            "",
            *([f"- {g}" for g in prof.tool_guidance_patches] or ["- (none)"]),
            "",
            "### Harness / Runtime Recommendations",
            "",
            *([f"- {h}" for h in proposal.harness_recommendations] or ["- (none)"]),
            "",
        ]
    )
    return "\n".join(lines).strip() + "\n"


def save_proposal(proposals_dir: Path, proposal: ImprovementProposal) -> Path:
    """Persist `ImprovementProposal` JSON and Markdown under `data/flywheel/proposals/`."""
    proposals_dir.mkdir(parents=True, exist_ok=True)
    json_path = proposals_dir / f"{proposal.proposal_id}.json"
    md_path = proposals_dir / f"{proposal.proposal_id}.md"
    json_path.write_text(
        json.dumps(proposal.model_dump(), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    md_path.write_text(render_proposal_markdown(proposal), encoding="utf-8")
    return json_path


def load_proposal(proposals_dir: Path, proposal_id: str) -> Optional[ImprovementProposal]:
    path = proposals_dir / f"{proposal_id}.json"
    if not path.is_file():
        return None
    return ImprovementProposal.model_validate(
        json.loads(path.read_text(encoding="utf-8"))
    )


def list_proposals(proposals_dir: Path) -> list[ImprovementProposal]:
    """List persisted M5 ImprovementProposals sorted chronologically."""
    if not proposals_dir.is_dir():
        return []
    out: list[ImprovementProposal] = []
    for path in sorted(proposals_dir.glob("*.json")):
        try:
            out.append(
                ImprovementProposal.model_validate(
                    json.loads(path.read_text(encoding="utf-8"))
                )
            )
        except Exception:
            continue
    out.sort(key=lambda p: p.created_at)
    return out


async def generate_improvement_proposal(
    config: AppConfig,
    *,
    eval_report: EvalRunReport,
    baseline_version: str = "v1_baseline",
    proposed_version: Optional[str] = None,
    baseline_candidate_id: Optional[str] = None,
    target_spec_ids: Optional[list[str]] = None,
    max_targets: int = 3,
    model_override: Optional[str] = None,
    temperature_override: Optional[float] = None,
    client: Optional[DeepSeekClient] = None,
) -> tuple[ImprovementProposal, Path, Path]:
    """Synthesize a targeted `AgentProfile` draft from M4 diagnostics using Strong Model.

    Returns `(proposal, proposal_json_path, profile_yaml_path)`.
    """
    assert_dev_only_eval_report(eval_report)
    baseline_profile = (
        load_agent_profile(config.agents_dir, baseline_version)
        or ensure_baseline_profile(config.agents_dir)
    )
    next_ver = (proposed_version or infer_next_version_name(baseline_version)).strip()

    resolved_cand_id, targets, failed_by_spec = select_improvement_targets(
        eval_report,
        baseline_version=baseline_version,
        baseline_candidate_id=baseline_candidate_id,
        target_spec_ids=target_spec_ids,
        max_targets=max_targets,
    )

    user_prompt = _build_improver_user_prompt(
        baseline_profile=baseline_profile,
        eval_report=eval_report,
        baseline_candidate_id=resolved_cand_id,
        targets=targets,
        failed_by_spec=failed_by_spec,
        proposed_version=next_ver,
    )

    owns_client = client is None
    active_client = client or DeepSeekClient(config)
    usage = TokenUsage()
    try:
        if owns_client:
            await active_client.__aenter__()
        resp = await active_client.chat_completion(
            messages=[
                {"role": "system", "content": IMPROVER_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            role_cfg=config.roles.strong_model,
        )
        usage = resp.usage
    finally:
        if owns_client:
            await active_client.aclose()

    parsed = extract_json_object(resp.content)
    diagnosis_summary = str(parsed.get("diagnosis_summary") or "").strip()
    root_causes = parsed.get("per_target_root_causes") or {}
    if isinstance(root_causes, dict):
        for t in targets:
            rc = root_causes.get(t.spec_id)
            if isinstance(rc, str) and rc.strip():
                t.diagnosed_root_cause = rc.strip()

    guardrails = [
        str(x).strip()
        for x in (parsed.get("guardrail_patches") or [])
        if str(x).strip()
    ]
    tool_guidance = [
        str(x).strip()
        for x in (parsed.get("tool_guidance_patches") or [])
        if str(x).strip()
    ]
    harness_recs = [
        str(x).strip()
        for x in (parsed.get("harness_recommendations") or [])
        if str(x).strip()
    ]
    changelog = str(parsed.get("changelog") or "").strip() or (
        f"Targeted M5 upgrade addressing {', '.join(t.spec_id for t in targets)}"
    )

    target_model = model_override or baseline_profile.model
    target_role = (
        "source_agent_reasoner"
        if "reasoner" in target_model.lower()
        else baseline_profile.role_name
    )
    target_temp = (
        temperature_override
        if temperature_override is not None
        else (None if "reasoner" in target_model.lower() else baseline_profile.temperature)
    )

    proposed_profile = AgentProfile(
        version=next_ver,
        parent_version=baseline_profile.version,
        role_name=target_role,
        model=target_model,
        temperature=target_temp,
        system_prompt=baseline_profile.system_prompt,
        guardrail_patches=guardrails,
        tool_guidance_patches=tool_guidance,
        changelog=changelog,
        status="draft",
        metadata={
            "milestone": "M5",
            "source_eval_run_id": eval_report.run_id,
            "target_specs": [t.spec_id for t in targets],
            "harness_recommendations": harness_recs,
        },
    )

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    proposal_id = f"proposal_{next_ver}_{ts}"
    proposal = ImprovementProposal(
        proposal_id=proposal_id,
        source_eval_run_id=eval_report.run_id,
        baseline_version=baseline_profile.version,
        baseline_candidate_id=resolved_cand_id,
        proposed_version=next_ver,
        target_specs=targets,
        diagnosis_summary=diagnosis_summary,
        proposed_profile=proposed_profile,
        harness_recommendations=harness_recs,
        status="draft",
        usage=usage,
        metadata={"strong_model": resp.model},
    )

    profile_path = save_agent_profile(config.agents_dir, proposed_profile)
    proposal_path = save_proposal(config.proposals_dir, proposal)
    return proposal, proposal_path, profile_path
