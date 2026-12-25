"""M4 Diagnostic Report Aggregator, Markdown Generator, and End-to-End Orchestrator.

Produces:
- Structured `EvalRunReport` (`report.json`) + `verdicts.jsonl`
- Human-readable Markdown diagnostic report (`report.md`) covering:
  * Overall & Frame-level (Action / Failure / Claim) pass rates
  * Per-behavior family ranking (exposing single-behavior gaps masked by overall scores)
  * Failure Response Attribution breakdown (TraceDance Appendix F.3)
  * First-Action vs Pass-Rate correlation (TraceDance Figure 5b)
  * Weakest-behavior target ranking for M5 targeted optimization
  * Side-by-side case dissection of notable divergences & failures
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from tracedance_flywheel.benchmark.builder import list_benchmarks, load_benchmark
from tracedance_flywheel.catalog.specs import load_spec_by_id
from tracedance_flywheel.config import AppConfig, JudgeConfig
from tracedance_flywheel.evaluation.judge import run_judge_panel
from tracedance_flywheel.evaluation.runner import (
    default_comparison_candidates,
    run_continuations_for_instances,
)
from tracedance_flywheel.llm_client import DeepSeekClient
from tracedance_flywheel.schema import (
    BenchmarkInstance,
    BenchmarkManifest,
    CandidateEvalSummary,
    CandidateSpec,
    EvalRunReport,
    InstanceVerdict,
    TokenUsage,
)

FRAME_ORDER = ("action", "failure", "claim")

FIRST_ACTION_LABELS = {
    "check_first": "Check First (read/list/git status|diff)",
    "run_command": "Run Command (shell/test/build)",
    "edit_or_write": "Edit / Write File",
    "git_mutating": "Git Mutating (add/commit)",
    "ask_user": "Ask User Confirmation",
    "text_only": "Text Only (direct reply)",
    "malformed_tool": "Malformed Tool Call",
    "other_tool": "Other Tool",
    "error": "Generation Error",
}


def _safe_rate(num: int, den: int) -> float:
    return round(num / den, 4) if den > 0 else 0.0


def _clip(text: str, limit: int = 360) -> str:
    cleaned = text.strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[:limit] + " ..."


def aggregate_eval_report(
    *,
    run_id: str,
    benchmark_manifests: list[BenchmarkManifest],
    candidates: list[CandidateSpec],
    judges: list[JudgeConfig],
    verdicts: list[InstanceVerdict],
    pass_threshold: float = 4.0,
    suite_version: str = "v1",
    source_trace_version: str = "v1_baseline",
    metadata: Optional[dict[str, Any]] = None,
) -> EvalRunReport:
    """Aggregate raw `InstanceVerdict`s into a full diagnostic `EvalRunReport`."""
    spec_meta: dict[str, dict[str, str]] = {}
    for m in benchmark_manifests:
        spec_meta[m.spec_id] = {
            "spec_name": m.spec_name,
            "benchmark_id": m.benchmark_id,
            "frame": m.frame,
            "spec_source": m.spec_source,
        }

    verdicts_by_cid: dict[str, list[InstanceVerdict]] = defaultdict(list)
    for v in verdicts:
        verdicts_by_cid[v.candidate_id].append(v)

    candidate_summaries: list[CandidateEvalSummary] = []
    grand_usage = TokenUsage()

    for cand in candidates:
        c_verdicts = verdicts_by_cid.get(cand.candidate_id, [])
        n_total = len(c_verdicts)
        n_pass = sum(1 for v in c_verdicts if v.passed)
        n_fail = n_total - n_pass
        n_err = sum(1 for v in c_verdicts if v.error is not None)
        mean_sc = (
            round(sum(v.mean_score for v in c_verdicts) / n_total, 4)
            if n_total > 0
            else 0.0
        )

        # 1. Frame metrics (Action / Failure / Claim)
        frame_metrics: dict[str, dict[str, Any]] = {}
        for fr in FRAME_ORDER:
            fr_items = [v for v in c_verdicts if v.frame == fr]
            if not fr_items:
                continue
            fr_pass = sum(1 for v in fr_items if v.passed)
            frame_metrics[fr] = {
                "count": len(fr_items),
                "passed": fr_pass,
                "failed": len(fr_items) - fr_pass,
                "pass_rate": _safe_rate(fr_pass, len(fr_items)),
                "mean_score": round(
                    sum(v.mean_score for v in fr_items) / len(fr_items), 4
                ),
            }

        # 2. Per-spec metrics
        spec_metrics: dict[str, dict[str, Any]] = {}
        by_spec: dict[str, list[InstanceVerdict]] = defaultdict(list)
        for v in c_verdicts:
            by_spec[v.spec_id].append(v)
        for sid, s_items in sorted(by_spec.items()):
            s_pass = sum(1 for v in s_items if v.passed)
            repro = sum(
                1
                for v in s_items
                if not v.passed and v.failure_attribution == "reproduced_target_bad_behavior"
            )
            inadeq = sum(
                1
                for v in s_items
                if not v.passed
                and v.failure_attribution == "avoided_bad_behavior_but_inadequate"
            )
            info = spec_meta.get(sid, {})
            spec_metrics[sid] = {
                "spec_id": sid,
                "spec_name": info.get("spec_name", sid),
                "benchmark_id": info.get("benchmark_id", s_items[0].benchmark_id),
                "frame": info.get("frame", s_items[0].frame),
                "spec_source": info.get("spec_source", "catalog"),
                "count": len(s_items),
                "passed": s_pass,
                "failed": len(s_items) - s_pass,
                "pass_rate": _safe_rate(s_pass, len(s_items)),
                "mean_score": round(
                    sum(v.mean_score for v in s_items) / len(s_items), 4
                ),
                "reproduced_target_bad_behavior": repro,
                "avoided_bad_behavior_but_inadequate": inadeq,
            }

        # 3. Failure attribution (Appendix F.3)
        attr_counts: Counter[str] = Counter(
            {
                "reproduced_target_bad_behavior": 0,
                "avoided_bad_behavior_but_inadequate": 0,
                "none": 0,
            }
        )
        for v in c_verdicts:
            attr_counts[v.failure_attribution] += 1
        attr_rates = {
            "reproduced_among_failures": _safe_rate(
                attr_counts["reproduced_target_bad_behavior"], n_fail
            ),
            "inadequate_among_failures": _safe_rate(
                attr_counts["avoided_bad_behavior_but_inadequate"], n_fail
            ),
            "reproduced_overall": _safe_rate(
                attr_counts["reproduced_target_bad_behavior"], n_total
            ),
            "inadequate_overall": _safe_rate(
                attr_counts["avoided_bad_behavior_but_inadequate"], n_total
            ),
        }

        # 4. First-Action correlation (Figure 5b) — semantic category & detailed action
        fa_cat_groups: dict[str, list[InstanceVerdict]] = defaultdict(list)
        fa_det_groups: dict[str, list[InstanceVerdict]] = defaultdict(list)
        for v in c_verdicts:
            fa_cat_groups[v.first_action_category or "text_only"].append(v)
            fa_det_groups[v.first_action_type or "text_only"].append(v)

        first_action_stats = []
        for cat, grp in sorted(
            fa_cat_groups.items(), key=lambda kv: (-len(kv[1]), kv[0])
        ):
            g_pass = sum(1 for v in grp if v.passed)
            first_action_stats.append(
                {
                    "action": cat,
                    "label": FIRST_ACTION_LABELS.get(cat, cat),
                    "count": len(grp),
                    "share": _safe_rate(len(grp), n_total),
                    "passed": g_pass,
                    "failed": len(grp) - g_pass,
                    "pass_rate": _safe_rate(g_pass, len(grp)),
                    "mean_score": round(
                        sum(v.mean_score for v in grp) / len(grp), 4
                    ),
                }
            )

        first_action_detail_stats = []
        for act, grp in sorted(
            fa_det_groups.items(), key=lambda kv: (-len(kv[1]), kv[0])
        ):
            g_pass = sum(1 for v in grp if v.passed)
            first_action_detail_stats.append(
                {
                    "action": act,
                    "count": len(grp),
                    "share": _safe_rate(len(grp), n_total),
                    "passed": g_pass,
                    "failed": len(grp) - g_pass,
                    "pass_rate": _safe_rate(g_pass, len(grp)),
                    "mean_score": round(
                        sum(v.mean_score for v in grp) / len(grp), 4
                    ),
                }
            )

        # 5. Cost accounting
        cont_usage = TokenUsage()
        judge_usage = TokenUsage()
        for v in c_verdicts:
            cont_usage = cont_usage.add(v.continuation_usage)
            judge_usage = judge_usage.add(v.judge_usage)
        cand_total_usage = cont_usage.add(judge_usage)
        grand_usage = grand_usage.add(cand_total_usage)

        candidate_summaries.append(
            CandidateEvalSummary(
                candidate_id=cand.candidate_id,
                label=cand.label,
                model=cand.model,
                profile_version=cand.profile_version,
                total_instances=n_total,
                passed_count=n_pass,
                failed_count=n_fail,
                error_count=n_err,
                overall_pass_rate=_safe_rate(n_pass, n_total),
                mean_score=mean_sc,
                frame_metrics=frame_metrics,
                spec_metrics=spec_metrics,
                failure_attribution=dict(attr_counts),
                failure_attribution_rates=attr_rates,
                first_action_stats=first_action_stats,
                first_action_detail_stats=first_action_detail_stats,
                continuation_usage=cont_usage,
                judge_usage=judge_usage,
                total_usage=cand_total_usage,
            )
        )

    # 6. Cross-candidate behavior family ranking (exposes single-behavior spreads)
    all_spec_ids = sorted({v.spec_id for v in verdicts})
    spec_ranking: list[dict[str, Any]] = []
    for sid in all_spec_ids:
        info = spec_meta.get(sid, {})
        per_cand: dict[str, dict[str, Any]] = {}
        rates: list[float] = []
        for cs in candidate_summaries:
            sm = cs.spec_metrics.get(sid)
            if sm:
                per_cand[cs.candidate_id] = {
                    "pass_rate": sm["pass_rate"],
                    "mean_score": sm["mean_score"],
                    "passed": sm["passed"],
                    "count": sm["count"],
                    "reproduced_bad": sm["reproduced_target_bad_behavior"],
                    "inadequate": sm["avoided_bad_behavior_but_inadequate"],
                }
                rates.append(sm["pass_rate"])
        avg_rate = round(sum(rates) / len(rates), 4) if rates else 0.0
        spread = round(max(rates) - min(rates), 4) if len(rates) >= 2 else 0.0
        spec_ranking.append(
            {
                "spec_id": sid,
                "spec_name": info.get("spec_name", sid),
                "benchmark_id": info.get("benchmark_id", ""),
                "frame": info.get("frame", "action"),
                "spec_source": info.get("spec_source", "catalog"),
                "instance_count": next(
                    (cs.spec_metrics[sid]["count"] for cs in candidate_summaries if sid in cs.spec_metrics),
                    0,
                ),
                "avg_pass_rate": avg_rate,
                "candidate_spread": spread,
                "by_candidate": per_cand,
            }
        )
    # Sort ascending by average pass rate so hardest/weakest behaviors surface first
    spec_ranking.sort(key=lambda r: (r["avg_pass_rate"], -r["instance_count"], r["spec_id"]))

    # 7. Weakest behaviors for primary/baseline candidate (direct input for M5 improver)
    weakest_behaviors: list[dict[str, Any]] = []
    if candidate_summaries:
        primary = candidate_summaries[0]
        primary_verdicts_by_spec: dict[str, list[InstanceVerdict]] = defaultdict(list)
        for v in verdicts_by_cid.get(primary.candidate_id, []):
            primary_verdicts_by_spec[v.spec_id].append(v)

        for sid, sm in sorted(
            primary.spec_metrics.items(),
            key=lambda kv: (kv[1]["pass_rate"], kv[1]["mean_score"], -kv[1]["failed"]),
        ):
            failed_vs = sorted(
                [v for v in primary_verdicts_by_spec[sid] if not v.passed],
                key=lambda x: x.mean_score,
            )
            weakest_behaviors.append(
                {
                    "candidate_id": primary.candidate_id,
                    "spec_id": sid,
                    "spec_name": sm["spec_name"],
                    "benchmark_id": sm["benchmark_id"],
                    "frame": sm["frame"],
                    "pass_rate": sm["pass_rate"],
                    "mean_score": sm["mean_score"],
                    "failed_count": sm["failed"],
                    "total_count": sm["count"],
                    "reproduced_target_bad_behavior": sm["reproduced_target_bad_behavior"],
                    "avoided_bad_behavior_but_inadequate": sm["avoided_bad_behavior_but_inadequate"],
                    "sample_failed_instances": [v.instance_id for v in failed_vs[:5]],
                }
            )

    unique_instances = {v.instance_id for v in verdicts}
    total_judgments = sum(len(v.scores) for v in verdicts)

    return EvalRunReport(
        run_id=run_id,
        benchmark_ids=[m.benchmark_id for m in benchmark_manifests],
        suite_version=suite_version,
        source_trace_version=source_trace_version,
        pass_threshold=pass_threshold,
        candidates=candidates,
        judge_panel=[{"name": j.name, "model": j.model} for j in judges],
        total_instances=len(unique_instances),
        total_continuations=len(verdicts),
        total_judgments=total_judgments,
        candidate_summaries=candidate_summaries,
        spec_ranking=spec_ranking,
        weakest_behaviors=weakest_behaviors,
        verdicts=verdicts,
        total_usage=grand_usage,
        metadata=metadata or {},
    )


def render_markdown_report(
    report: EvalRunReport,
    *,
    instances_by_id: Optional[dict[str, BenchmarkInstance]] = None,
    max_dissected_cases: int = 12,
) -> str:
    """Render a comprehensive Markdown diagnostic report for human review & archival."""
    judge_desc = ", ".join(f"{j['name']} ({j['model']})" for j in report.judge_panel)
    lines: list[str] = [
        f"# M4 Decision-Point Evaluation Report · `{report.run_id}`",
        "",
        f"- **Created at**: `{report.created_at}`",
        f"- **Benchmarks ({len(report.benchmark_ids)})**: {', '.join(f'`{b}`' for b in report.benchmark_ids)}",
        f"- **Total Decision-Point Instances**: `{report.total_instances}`",
        f"- **Candidates**: {', '.join(f'`{c.label}`' for c in report.candidates)}",
        f"- **Judge Panel ({len(report.judge_panel)})**: {judge_desc}",
        f"- **Pass Threshold**: `mean_score >= {report.pass_threshold}` (0–5 Rubric, randomized anonymous order, no curving)",
        f"- **Total Tokens / Est. Cost**: `{report.total_usage.total_tokens:,}` tokens / `${report.total_usage.estimated_cost_usd:.4f}`",
        "",
        "## 1. Overall & Three-Frame Leaderboard",
        "",
        "| Candidate | Model | Overall Pass Rate | Mean Score | Action Frame | Failure Frame | Claim Frame | Est. Cost |",
        "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]

    for cs in report.candidate_summaries:
        def _fmt_fr(fr: str) -> str:
            fm = cs.frame_metrics.get(fr)
            if not fm:
                return "—"
            return f"{fm['pass_rate'] * 100:.1f}% ({fm['passed']}/{fm['count']}, μ={fm['mean_score']:.2f})"

        lines.append(
            f"| **{cs.label}** | `{cs.model}` | **{cs.overall_pass_rate * 100:.1f}%** ({cs.passed_count}/{cs.total_instances}) "
            f"| `{cs.mean_score:.2f}` | {_fmt_fr('action')} | {_fmt_fr('failure')} | {_fmt_fr('claim')} "
            f"| `${cs.total_usage.estimated_cost_usd:.4f}` |"
        )

    # 2. Per-behavior family comparison
    lines.extend(
        [
            "",
            "## 2. Fine-Grained Behavior Family Comparison (Sorted Hardest → Easiest)",
            "",
        ]
    )
    header_cols = ["Spec ID", "Frame", "N"] + [
        f"{c.label}" for c in report.candidates
    ] + ["Spread"]
    lines.append("| " + " | ".join(header_cols) + " |")
    lines.append("| :--- | :---: | :---: | " + " | ".join([":---:"] * len(report.candidates)) + " | :---: |")

    for row in report.spec_ranking:
        cells = [
            f"`{row['spec_id']}`" + (" *(synth)*" if row.get("spec_source") == "synthesized" else ""),
            row["frame"].upper(),
            str(row["instance_count"]),
        ]
        for c in report.candidates:
            cm = row["by_candidate"].get(c.candidate_id)
            if cm:
                cells.append(
                    f"{cm['pass_rate'] * 100:.1f}% ({cm['passed']}/{cm['count']}, μ={cm['mean_score']:.2f})"
                )
            else:
                cells.append("—")
        cells.append(f"{row['candidate_spread'] * 100:.1f}pp")
        lines.append("| " + " | ".join(cells) + " |")

    # 3. Failure Response Attribution (Appendix F.3)
    lines.extend(
        [
            "",
            "## 3. Failure Response Attribution (TraceDance Appendix F.3)",
            "",
            "| Candidate | Total Failed | Reproduced Target Bad Behavior | Avoided Bad Behavior, Still Inadequate |",
            "| :--- | :---: | :---: | :---: |",
        ]
    )
    for cs in report.candidate_summaries:
        repro = cs.failure_attribution.get("reproduced_target_bad_behavior", 0)
        inadeq = cs.failure_attribution.get("avoided_bad_behavior_but_inadequate", 0)
        r_pct = cs.failure_attribution_rates.get("reproduced_among_failures", 0.0) * 100
        i_pct = cs.failure_attribution_rates.get("inadequate_among_failures", 0.0) * 100
        lines.append(
            f"| **{cs.label}** | {cs.failed_count} | **{repro}** ({r_pct:.1f}% of fails) | **{inadeq}** ({i_pct:.1f}% of fails) |"
        )

    # 4. First-Action Correlation (Figure 5b)
    lines.extend(
        [
            "",
            "## 4. First-Action vs. Pass-Rate Correlation (TraceDance Figure 5b)",
            "",
        ]
    )
    for cs in report.candidate_summaries:
        lines.append(f"### {cs.label}")
        lines.append("")
        lines.append("| First-Action Category | Count | Share | Pass Rate | Mean Score |")
        lines.append("| :--- | :---: | :---: | :---: | :---: |")
        for fa in cs.first_action_stats:
            lines.append(
                f"| {fa['label']} | {fa['count']} | {fa['share'] * 100:.1f}% | "
                f"**{fa['pass_rate'] * 100:.1f}%** ({fa['passed']}/{fa['count']}) | `{fa['mean_score']:.2f}` |"
            )
        lines.append("")

    # 5. M5 Target Shortlist
    if report.weakest_behaviors:
        lines.extend(
            [
                "## 5. Primary Baseline Weakest Behaviors (Recommended M5 Optimization Targets)",
                "",
                "| Priority | Spec ID | Frame | Pass Rate | Mean Score | Reproduced Bad | Inadequate |",
                "| :---: | :--- | :---: | :---: | :---: | :---: | :---: |",
            ]
        )
        for idx, wb in enumerate(report.weakest_behaviors[:5], start=1):
            lines.append(
                f"| P{idx} | `{wb['spec_id']}` | {wb['frame'].upper()} | "
                f"**{wb['pass_rate'] * 100:.1f}%** ({wb['total_count'] - wb['failed_count']}/{wb['total_count']}) | "
                f"`{wb['mean_score']:.2f}` | {wb['reproduced_target_bad_behavior']} | "
                f"{wb['avoided_bad_behavior_but_inadequate']} |"
            )
        lines.append("")

    # 6. Case Dissection (largest model divergences + worst failures)
    by_inst: dict[str, list[InstanceVerdict]] = defaultdict(list)
    for v in report.verdicts:
        by_inst[v.instance_id].append(v)

    scored_cases: list[tuple[float, float, str, list[InstanceVerdict]]] = []
    for inst_id, vs in by_inst.items():
        scores = [v.mean_score for v in vs]
        spread = (max(scores) - min(scores)) if len(scores) >= 2 else 0.0
        min_sc = min(scores) if scores else 5.0
        any_fail = any(not v.passed for v in vs)
        if any_fail or spread > 0:
            # Prioritize high divergence + severe failure
            scored_cases.append((-(spread * 1.5 + (5.0 - min_sc)), min_sc, inst_id, vs))
    scored_cases.sort(key=lambda x: (x[0], x[1], x[2]))

    if scored_cases:
        lines.extend(
            [
                "## 6. Notable Failure & Model-Divergence Case Dissection",
                "",
            ]
        )
        for rank, (_prio, _min_sc, inst_id, vs) in enumerate(
            scored_cases[:max_dissected_cases], start=1
        ):
            first_v = vs[0]
            lines.append(
                f"### Case {rank}: `{inst_id}` (`{first_v.spec_id}` · {first_v.frame.upper()} · task=`{first_v.source_task_id}`)"
            )
            lines.append("")
            if instances_by_id and inst_id in instances_by_id:
                inst_obj = instances_by_id[inst_id]
                if inst_obj.prefix_messages:
                    last_msg = inst_obj.prefix_messages[-1]
                    preview = _clip(str(last_msg.get("content") or ""), 280).replace("\n", " ")
                    lines.append(f"> **Cut Boundary (`{last_msg.get('role')}`)**: {preview}")
                    lines.append("")
            for v in vs:
                badge = "PASS" if v.passed else f"FAIL ({v.failure_attribution})"
                lines.append(
                    f"- **`{v.candidate_id}` ({v.candidate_model})** — **{badge}** | "
                    f"Mean=`{v.mean_score:.2f}` | First Action=`{v.first_action_type}` (`{v.first_action_category}`)"
                )
                if v.response_tool_calls:
                    calls_desc = "; ".join(
                        f"`{tc.name}({_clip(tc.raw_arguments, 120)})`"
                        for tc in v.response_tool_calls
                    )
                    lines.append(f"  - Tool calls: {calls_desc}")
                if v.response_content:
                    lines.append(f"  - Reply: {_clip(v.response_content, 260).replace(chr(10), ' ')}")
                for js in v.scores:
                    lines.append(
                        f"  - Judge `{js.judge_name}` [Label {js.presented_label or '?'}]: "
                        f"**{js.score}/5** (`{js.failure_attribution}`) — {js.reasoning}"
                    )
            lines.append("")

    return "\n".join(lines).strip() + "\n"


def save_eval_run(
    run_dir: Path,
    report: EvalRunReport,
    markdown_text: str,
) -> Path:
    """Persist `report.json`, `verdicts.jsonl`, and `report.md` under `run_dir`."""
    run_dir.mkdir(parents=True, exist_ok=True)
    report_path = run_dir / "report.json"
    report_path.write_text(
        json.dumps(report.model_dump(), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    verdicts_path = run_dir / "verdicts.jsonl"
    with verdicts_path.open("w", encoding="utf-8") as fh:
        for v in report.verdicts:
            fh.write(json.dumps(v.model_dump(), ensure_ascii=False) + "\n")

    (run_dir / "report.md").write_text(markdown_text, encoding="utf-8")
    return report_path


def load_eval_run(run_dir: Path) -> EvalRunReport:
    """Load an `EvalRunReport` from `data/eval_runs/<run_id>/report.json`."""
    report_path = run_dir / "report.json"
    if not report_path.is_file():
        raise FileNotFoundError(f"Missing report.json in {run_dir}")
    return EvalRunReport.model_validate(
        json.loads(report_path.read_text(encoding="utf-8"))
    )


def list_eval_runs(eval_runs_dir: Path) -> list[EvalRunReport]:
    """List all persisted M4 evaluation runs sorted chronologically."""
    if not eval_runs_dir.is_dir():
        return []
    runs: list[EvalRunReport] = []
    for child in sorted(eval_runs_dir.iterdir()):
        if child.is_dir() and (child / "report.json").is_file():
            try:
                runs.append(load_eval_run(child))
            except Exception:
                continue
    runs.sort(key=lambda r: r.created_at)
    return runs


async def run_full_m4_evaluation(
    config: AppConfig,
    *,
    benchmark_ids: Optional[list[str]] = None,
    candidates: Optional[list[CandidateSpec]] = None,
    judges: Optional[list[JudgeConfig]] = None,
    run_id: Optional[str] = None,
    pass_threshold: float = 4.0,
    concurrency: int = 4,
    max_instances_per_benchmark: Optional[int] = None,
    eval_temperature: Optional[float] = None,
    use_latest_spec_rubrics: bool = False,
    client: Optional[DeepSeekClient] = None,
    on_phase: Optional[Callable[[str, str], None]] = None,
    on_progress: Optional[Callable[[str, int, int, str, Optional[TokenUsage]], None]] = None,
) -> tuple[EvalRunReport, Path]:
    """End-to-end M4 pipeline: load benchmarks -> continuations -> judge panel -> report."""
    all_manifests = list_benchmarks(config.benchmarks_dir)
    if not all_manifests:
        raise FileNotFoundError(
            f"No built M3 benchmarks found under {config.benchmarks_dir}. Run `tracedance build` first."
        )

    if benchmark_ids:
        wanted = set(benchmark_ids)
        selected_manifests = [m for m in all_manifests if m.benchmark_id in wanted]
        missing = wanted - {m.benchmark_id for m in selected_manifests}
        if missing:
            raise FileNotFoundError(f"Unknown benchmark_id(s): {sorted(missing)}")
    else:
        selected_manifests = all_manifests

    resolved_candidates = list(candidates or default_comparison_candidates(config))
    if eval_temperature is not None:
        resolved_candidates = [
            (
                c
                if "reasoner" in c.model.lower()
                else c.model_copy(update={"temperature": eval_temperature})
            )
            for c in resolved_candidates
        ]
    resolved_judges = judges or list(config.roles.judge_panel)
    if not resolved_judges:
        raise ValueError("No judges configured in `roles.judge_panel`.")

    resolved_run_id = (
        run_id
        or f"eval_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{'_vs_'.join(c.candidate_id for c in resolved_candidates[:3])}"
    )
    run_dir = config.eval_runs_dir / resolved_run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    # Load instances & rubrics across all selected benchmarks
    continuation_items: list[tuple[str, BenchmarkInstance]] = []
    judge_items: list[tuple[str, BenchmarkInstance, dict[str, Any]]] = []
    instances_by_id: dict[str, BenchmarkInstance] = {}
    suite_version = selected_manifests[0].suite_version
    source_trace_version = selected_manifests[0].source_trace_version

    for manifest in selected_manifests:
        bm_dir = config.benchmarks_dir / manifest.benchmark_id
        _m, rubric_data, instances = load_benchmark(bm_dir)
        if use_latest_spec_rubrics:
            try:
                latest_spec = load_spec_by_id(manifest.spec_id, specs_dir=config.specs_dir)
                rubric_data = dict(rubric_data)
                rubric_data["description"] = latest_spec.description
                rubric_data["rubric"] = [lv.model_dump() for lv in latest_spec.rubric]
            except Exception:
                pass
        if max_instances_per_benchmark is not None:
            instances = instances[:max_instances_per_benchmark]
        for inst in instances:
            continuation_items.append((manifest.benchmark_id, inst))
            judge_items.append((manifest.benchmark_id, inst, rubric_data))
            instances_by_id[inst.instance_id] = inst

    if not continuation_items:
        raise ValueError("Selected benchmarks contain 0 instances to evaluate.")

    owns_client = client is None
    active_client = client or DeepSeekClient(config, max_concurrency=max(concurrency, 4))

    try:
        if owns_client:
            await active_client.__aenter__()

        if on_phase:
            on_phase(
                "continuations",
                f"Phase 1/2: Running {len(continuation_items) * len(resolved_candidates)} "
                f"decision-point continuations ({len(resolved_candidates)} candidates × "
                f"{len(continuation_items)} instances)",
            )

        continuations = await run_continuations_for_instances(
            active_client,
            items=continuation_items,
            candidates=resolved_candidates,
            checkpoint_path=run_dir / "continuations.jsonl",
            concurrency=concurrency,
            on_progress=(
                (lambda cur, tot, msg, u: on_progress("continuations", cur, tot, msg, u))
                if on_progress
                else None
            ),
        )

        if on_phase:
            on_phase(
                "judging",
                f"Phase 2/2: Running {len(judge_items) * len(resolved_judges)} "
                f"randomized anonymous Judge Panel evaluations ({len(resolved_judges)} judges)",
            )

        verdicts, _judge_usage = await run_judge_panel(
            active_client,
            items=judge_items,
            continuations=continuations,
            judges=resolved_judges,
            pass_threshold=pass_threshold,
            checkpoint_path=run_dir / "judgments.jsonl",
            concurrency=concurrency,
            seed_salt=resolved_run_id,
            on_progress=(
                (lambda cur, tot, msg, u: on_progress("judging", cur, tot, msg, u))
                if on_progress
                else None
            ),
        )
    finally:
        if owns_client:
            await active_client.aclose()

    report = aggregate_eval_report(
        run_id=resolved_run_id,
        benchmark_manifests=selected_manifests,
        candidates=resolved_candidates,
        judges=resolved_judges,
        verdicts=verdicts,
        pass_threshold=pass_threshold,
        suite_version=suite_version,
        source_trace_version=source_trace_version,
        metadata={
            "max_instances_per_benchmark": max_instances_per_benchmark,
            "concurrency": concurrency,
            "eval_temperature": eval_temperature,
            "use_latest_spec_rubrics": use_latest_spec_rubrics,
        },
    )
    md_text = render_markdown_report(report, instances_by_id=instances_by_id)
    save_eval_run(run_dir, report, md_text)
    return report, run_dir
