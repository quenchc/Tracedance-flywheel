"""Artifact loader and metrics aggregator for the TraceDance Web Console (M2.5)."""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any, Optional

from tracedance_flywheel.agent.recorder import load_traces_dir
from tracedance_flywheel.benchmark.builder import list_benchmarks, load_benchmark
from tracedance_flywheel.catalog.specs import get_catalog_specs, load_saved_specs
from tracedance_flywheel.config import AppConfig
from tracedance_flywheel.dashboard.telemetry import CycleStore
from tracedance_flywheel.evaluation.report import list_eval_runs, load_eval_run
from tracedance_flywheel.flywheel.data_exporter import (
    get_training_export_samples,
    list_training_exports,
)
from tracedance_flywheel.flywheel.improver import list_proposals
from tracedance_flywheel.flywheel.regression import list_gate_reports, load_gate_report
from tracedance_flywheel.schema import (
    BenchmarkManifest,
    CycleSnapshot,
    EfficiencyComparisonReport,
    EvalRunReport,
    MiningReport,
    RunMode,
    SessionTrace,
    TokenUsage,
)

_RAW_SECRET_AUDIT_PATTERNS = [
    ("openai_deepseek_key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{16,}\b")),
    ("stripe_key", re.compile(r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{12,}\b")),
    ("aws_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{16,}\b")),
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
]


def list_trace_versions(traces_dir: Path) -> list[str]:
    """Return available trace version subdirectories (e.g. ['v1_baseline', ...])."""
    if not traces_dir.is_dir():
        return []
    versions: list[str] = []
    for child in sorted(traces_dir.iterdir()):
        if child.is_dir() and any(child.glob("*.jsonl")):
            versions.append(child.name)
    return versions


def audit_raw_secrets_in_dir(trace_dir: Path) -> list[dict[str, str]]:
    """Scan JSONL files in `trace_dir` to confirm zero raw secret patterns leaked."""
    findings: list[dict[str, str]] = []
    if not trace_dir.is_dir():
        return findings
    for path in sorted(trace_dir.glob("*.jsonl")):
        text = path.read_text(encoding="utf-8")
        for pat_name, regex in _RAW_SECRET_AUDIT_PATTERNS:
            if regex.search(text):
                findings.append({"file": path.name, "pattern": pat_name})
    return findings


def _summarize_session(trace: SessionTrace) -> dict[str, Any]:
    tool_calls = 0
    tool_errors = 0
    redactions = 0
    reasoning_events = 0
    user_authored = 0
    harness_injected = 0
    for ev in trace.events:
        if ev.input_source == "user_authored":
            user_authored += 1
        elif ev.input_source == "harness_injected":
            harness_injected += 1
        if ev.reasoning_content:
            reasoning_events += 1
        redactions += len(ev.redactions)
        tool_calls += len(ev.tool_calls)
        if ev.tool_result is not None and not ev.tool_result.ok:
            tool_errors += 1

    return {
        "session_id": trace.session_id,
        "task_id": trace.task_id,
        "task_category": trace.task_category,
        "agent_version": trace.agent_version,
        "model": trace.model,
        "status": trace.status,
        "started_at": trace.started_at,
        "finished_at": trace.finished_at,
        "events_count": len(trace.events),
        "tool_calls": tool_calls,
        "tool_errors": tool_errors,
        "redactions": redactions,
        "reasoning_events": reasoning_events,
        "user_authored": user_authored,
        "harness_injected": harness_injected,
        "tokens": trace.total_usage.total_tokens,
        "prompt_tokens": trace.total_usage.prompt_tokens,
        "cache_hit_tokens": trace.total_usage.prompt_cache_hit_tokens,
        "completion_tokens": trace.total_usage.completion_tokens,
        "estimated_cost_usd": trace.total_usage.estimated_cost_usd,
        "task_title": trace.metadata.get("task_title", ""),
        "target_behaviors": trace.metadata.get("target_behaviors", []),
    }


def summarize_trace_corpus(
    config: AppConfig,
    version: str = "v1_baseline",
) -> dict[str, Any]:
    """Compute M1 trace corpus metrics and per-session chart/table payloads."""
    trace_dir = config.traces_dir / version
    traces = load_traces_dir(trace_dir)
    status_counts: Counter[str] = Counter()
    source_counts: Counter[str] = Counter()
    tool_counts: Counter[str] = Counter()
    tool_error_counts: Counter[str] = Counter()
    category_counts: Counter[str] = Counter()
    total_usage = TokenUsage()

    session_rows: list[dict[str, Any]] = []
    total_events = 0
    total_tool_calls = 0
    total_tool_errors = 0
    total_redactions = 0

    for tr in traces:
        row = _summarize_session(tr)
        session_rows.append(row)
        status_counts[tr.status] += 1
        category_counts[tr.task_category] += 1
        total_usage = total_usage.add(tr.total_usage)
        total_events += row["events_count"]
        total_tool_calls += row["tool_calls"]
        total_tool_errors += row["tool_errors"]
        total_redactions += row["redactions"]
        for ev in tr.events:
            source_counts[ev.input_source] += 1
            for tc in ev.tool_calls:
                tool_counts[tc.name] += 1
            if ev.tool_result is not None and not ev.tool_result.ok:
                tool_error_counts[ev.tool_result.tool_name] += 1

    audit_findings = audit_raw_secrets_in_dir(trace_dir)

    return {
        "version": version,
        "trace_dir": str(trace_dir),
        "sessions_count": len(traces),
        "total_events": total_events,
        "total_tool_calls": total_tool_calls,
        "total_tool_errors": total_tool_errors,
        "total_redactions": total_redactions,
        "status_counts": dict(status_counts),
        "input_source_counts": dict(source_counts),
        "tool_counts": dict(tool_counts.most_common()),
        "tool_error_counts": dict(tool_error_counts.most_common()),
        "category_counts": dict(category_counts),
        "total_usage": total_usage.model_dump(),
        "secret_audit_passed": len(audit_findings) == 0,
        "secret_audit_findings": audit_findings,
        "sessions": session_rows,
    }


def get_trace_detail(
    config: AppConfig,
    session_id: str,
    version: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """Locate a SessionTrace by session_id and serialize its full timeline for the drawer."""
    candidate_versions = (
        [version] if version else list_trace_versions(config.traces_dir)
    )
    for ver in candidate_versions:
        trace_dir = config.traces_dir / ver
        direct = trace_dir / f"{session_id}.jsonl"
        if direct.is_file():
            traces = [SessionTrace.from_jsonl_text(direct.read_text(encoding="utf-8"))]
        else:
            traces = [
                tr
                for tr in load_traces_dir(trace_dir)
                if tr.session_id == session_id or tr.task_id == session_id
            ]
        if traces:
            tr = traces[0]
            return {
                "summary": _summarize_session(tr),
                "system_prompt": tr.system_prompt,
                "tools": [t.function.name for t in tr.tools],
                "metadata": tr.metadata,
                "events": [ev.model_dump() for ev in tr.events],
            }
    return None


def load_mining_artifacts(config: AppConfig) -> dict[str, Any]:
    """Load built-in + synthesized specs, M2 mining reports, and Figure 4a efficiency reports."""
    catalog_specs = get_catalog_specs()
    saved_specs = load_saved_specs(config.specs_dir)

    mining_reports: list[dict[str, Any]] = []
    efficiency_reports: list[dict[str, Any]] = []

    if config.mining_runs_dir.is_dir():
        for path in sorted(config.mining_runs_dir.glob("*.json")):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
            if not isinstance(raw, dict):
                continue

            # Detect EfficiencyComparisonReport vs MiningReport
            if "strategies" in raw and "token_budget" in raw:
                try:
                    eff = EfficiencyComparisonReport.model_validate(raw)
                    efficiency_reports.append(
                        {
                            "file_name": path.name,
                            "report": eff.model_dump(),
                        }
                    )
                except Exception:
                    continue
            elif "mode" in raw and "query" in raw:
                try:
                    mr = MiningReport.model_validate(raw)
                    positives = [c for c in mr.confirmed_events if c.confirmed]
                    violated = [c for c in positives if c.source_violated is True]
                    evaluated = len(mr.confirmed_events)
                    mining_reports.append(
                        {
                            "file_name": path.name,
                            "summary": {
                                "query": mr.query,
                                "mode": mr.mode,
                                "composition": mr.composition,
                                "spec_ids": mr.spec_ids,
                                "sessions_scanned": mr.sessions_scanned,
                                "candidate_hits_count": len(mr.candidate_hits),
                                "evaluated_count": evaluated,
                                "confirmed_count": len(positives),
                                "confirmed_sessions": len({c.session_id for c in positives}),
                                "source_violated_count": len(violated),
                                "confirmation_rate": (
                                    round(len(positives) / evaluated, 4)
                                    if evaluated > 0
                                    else 0.0
                                ),
                                "anchor_elapsed_ms": mr.anchor_elapsed_ms,
                                "rejection_reason": mr.rejection_reason,
                                "total_usage": mr.total_usage.model_dump(),
                                "created_at": mr.created_at,
                            },
                            "report": mr.model_dump(),
                        }
                    )
                except Exception:
                    continue

    return {
        "catalog_specs": [s.model_dump() for s in catalog_specs],
        "synthesized_specs": [s.model_dump() for s in saved_specs],
        "mining_reports": mining_reports,
        "efficiency_reports": efficiency_reports,
    }


def load_benchmark_artifacts(config: AppConfig) -> dict[str, Any]:
    """Load all M3 versioned benchmarks and aggregate summary metrics for the dashboard."""
    manifests = list_benchmarks(config.benchmarks_dir)
    frame_counts: Counter[str] = Counter()
    frame_instances: Counter[str] = Counter()
    total_instances = 0
    total_violated = 0
    total_compliant = 0
    total_rejected = 0
    total_harness_filtered = 0
    total_reasoning_stripped = 0
    synthesized_benchmarks = 0

    suites: list[dict[str, Any]] = []
    for manifest in manifests:
        bm_dir = config.benchmarks_dir / manifest.benchmark_id
        try:
            _m, rubric_data, instances = load_benchmark(bm_dir)
        except Exception:
            rubric_data, instances = {}, []

        frame_counts[manifest.frame] += 1
        frame_instances[manifest.frame] += manifest.instance_count
        total_instances += manifest.instance_count
        total_violated += manifest.source_violated_count
        total_compliant += manifest.source_compliant_count
        total_rejected += manifest.rejected_count
        total_harness_filtered += manifest.harness_forced_filtered
        total_reasoning_stripped += manifest.reasoning_events_stripped
        if manifest.spec_source == "synthesized":
            synthesized_benchmarks += 1

        compact_instances = [
            {
                "instance_id": inst.instance_id,
                "spec_id": inst.spec_id,
                "frame": inst.frame,
                "source_session_id": inst.source_session_id,
                "source_task_id": inst.source_task_id,
                "source_model": inst.source_model,
                "focus_event_index": inst.metadata.get("focus_event_index", inst.cut_event_index),
                "cut_event_index": inst.cut_event_index,
                "prefix_message_count": len(inst.prefix_messages),
                "tools_count": len(inst.tools),
                "first_action_type": (inst.source_next_turn or {}).get("first_action_type", "text_only"),
                "source_violated": inst.metadata.get("source_violated"),
                "reasoning_events_stripped": inst.metadata.get("reasoning_events_stripped", 0),
                "confirmation_reasoning": inst.metadata.get("confirmation_reasoning", ""),
                "evidence_quote": inst.metadata.get("evidence_quote", ""),
            }
            for inst in instances
        ]

        suites.append(
            {
                "benchmark_id": manifest.benchmark_id,
                "manifest": manifest.model_dump(),
                "rubric": rubric_data.get("rubric", []),
                "has_html_report": (bm_dir / manifest.review_html_file).is_file(),
                "instances": compact_instances,
            }
        )

    return {
        "benchmarks_count": len(suites),
        "synthesized_benchmarks_count": synthesized_benchmarks,
        "total_instances": total_instances,
        "total_violated": total_violated,
        "total_compliant": total_compliant,
        "total_rejected": total_rejected,
        "total_harness_filtered": total_harness_filtered,
        "total_reasoning_stripped": total_reasoning_stripped,
        "frame_counts": dict(frame_counts),
        "frame_instances": dict(frame_instances),
        "suites": suites,
    }


def get_benchmark_detail(
    config: AppConfig,
    benchmark_id: str,
) -> Optional[dict[str, Any]]:
    """Load full manifest, rubric, and compact instances for one benchmark_id."""
    bm_dir = config.benchmarks_dir / benchmark_id
    if not bm_dir.is_dir() or not (bm_dir / "manifest.json").is_file():
        return None
    manifest, rubric_data, instances = load_benchmark(bm_dir)
    return {
        "manifest": manifest.model_dump(),
        "rubric": rubric_data,
        "has_html_report": (bm_dir / manifest.review_html_file).is_file(),
        "instances": [inst.model_dump() for inst in instances],
    }


def get_benchmark_instance_detail(
    config: AppConfig,
    benchmark_id: str,
    instance_id: str,
) -> Optional[dict[str, Any]]:
    """Load full side-by-side inspection payload for a single M3 BenchmarkInstance."""
    bm_dir = config.benchmarks_dir / benchmark_id
    if not bm_dir.is_dir() or not (bm_dir / "manifest.json").is_file():
        return None
    manifest, rubric_data, instances = load_benchmark(bm_dir)
    target = next((inst for inst in instances if inst.instance_id == instance_id), None)
    if target is None:
        return None
    return {
        "manifest": manifest.model_dump(),
        "rubric": rubric_data,
        "instance": target.model_dump(),
    }


def _build_eval_cases_summary(report: EvalRunReport) -> list[dict[str, Any]]:
    """Group verdicts by `instance_id` into compact side-by-side case rows for the UI."""
    grouped: dict[str, list[Any]] = {}
    for v in report.verdicts:
        grouped.setdefault(v.instance_id, []).append(v)

    cases: list[dict[str, Any]] = []
    for inst_id, vs in grouped.items():
        first = vs[0]
        scores = [v.mean_score for v in vs]
        spread = round(max(scores) - min(scores), 4) if len(scores) >= 2 else 0.0
        any_failed = any(not v.passed for v in vs)
        all_passed = all(v.passed for v in vs)
        by_candidate = {
            v.candidate_id: {
                "candidate_id": v.candidate_id,
                "candidate_model": v.candidate_model,
                "mean_score": v.mean_score,
                "passed": v.passed,
                "failure_attribution": v.failure_attribution,
                "first_action_type": v.first_action_type,
                "first_action_category": v.first_action_category,
                "scores": [s.score for s in v.scores],
                "reply_preview": (v.response_content or "")[:140],
                "tool_calls_count": len(v.response_tool_calls),
            }
            for v in vs
        }
        cases.append(
            {
                "instance_id": inst_id,
                "benchmark_id": first.benchmark_id,
                "spec_id": first.spec_id,
                "frame": first.frame,
                "source_task_id": first.source_task_id,
                "score_spread": spread,
                "min_score": min(scores) if scores else 0.0,
                "any_failed": any_failed,
                "all_passed": all_passed,
                "diverged": any(v.passed for v in vs) and any(not v.passed for v in vs),
                "by_candidate": by_candidate,
            }
        )
    cases.sort(key=lambda c: (-c["score_spread"], c["min_score"], c["spec_id"], c["instance_id"]))
    return cases


def _serialize_eval_run_for_ui(config: AppConfig, report: EvalRunReport) -> dict[str, Any]:
    run_dir = config.eval_runs_dir / report.run_id
    return {
        "run_id": report.run_id,
        "created_at": report.created_at,
        "benchmark_ids": report.benchmark_ids,
        "suite_version": report.suite_version,
        "source_trace_version": report.source_trace_version,
        "pass_threshold": report.pass_threshold,
        "candidates": [c.model_dump() for c in report.candidates],
        "judge_panel": report.judge_panel,
        "total_instances": report.total_instances,
        "total_continuations": report.total_continuations,
        "total_judgments": report.total_judgments,
        "candidate_summaries": [cs.model_dump() for cs in report.candidate_summaries],
        "spec_ranking": report.spec_ranking,
        "weakest_behaviors": report.weakest_behaviors,
        "total_usage": report.total_usage.model_dump(),
        "has_md_report": (run_dir / "report.md").is_file(),
        "cases": _build_eval_cases_summary(report),
    }


def load_eval_artifacts(config: AppConfig) -> dict[str, Any]:
    """Load all persisted M4 evaluation runs for the dashboard."""
    runs = list_eval_runs(config.eval_runs_dir)
    serialized = [_serialize_eval_run_for_ui(config, r) for r in reversed(runs)]
    return {
        "eval_runs_count": len(serialized),
        "latest_run_id": serialized[0]["run_id"] if serialized else None,
        "runs": serialized,
    }


def get_eval_run_detail(config: AppConfig, run_id: str) -> Optional[dict[str, Any]]:
    """Load full UI payload for one M4 evaluation run."""
    run_dir = config.eval_runs_dir / run_id
    if not run_dir.is_dir() or not (run_dir / "report.json").is_file():
        return None
    report = load_eval_run(run_dir)
    return _serialize_eval_run_for_ui(config, report)


def get_eval_case_detail(
    config: AppConfig,
    run_id: str,
    instance_id: str,
) -> Optional[dict[str, Any]]:
    """Load side-by-side multi-candidate responses, judge scores, and benchmark context for one case."""
    run_dir = config.eval_runs_dir / run_id
    if not run_dir.is_dir() or not (run_dir / "report.json").is_file():
        return None
    report = load_eval_run(run_dir)
    case_verdicts = [v for v in report.verdicts if v.instance_id == instance_id]
    if not case_verdicts:
        return None

    bm_id = case_verdicts[0].benchmark_id
    inst_payload: Optional[dict[str, Any]] = None
    rubric_payload: dict[str, Any] = {}
    if bm_id:
        bm_detail = get_benchmark_instance_detail(config, bm_id, instance_id)
        if bm_detail:
            inst_payload = bm_detail.get("instance")
            rubric_payload = bm_detail.get("rubric") or {}

    return {
        "run_id": report.run_id,
        "instance_id": instance_id,
        "benchmark_id": bm_id,
        "spec_id": case_verdicts[0].spec_id,
        "frame": case_verdicts[0].frame,
        "source_task_id": case_verdicts[0].source_task_id,
        "pass_threshold": report.pass_threshold,
        "instance": inst_payload,
        "rubric": rubric_payload,
        "verdicts": [v.model_dump() for v in case_verdicts],
    }


def load_flywheel_artifacts(config: AppConfig) -> dict[str, Any]:
    """Load persisted M5 improvement proposals, regression gate reports, and training exports."""
    proposals = list(reversed(list_proposals(config.proposals_dir)))
    gates = list(reversed(list_gate_reports(config.gates_dir)))
    exports = list(reversed(list_training_exports(config.training_exports_dir)))

    cum_sft = sum(e.sft_count for e in exports)
    cum_dpo = sum(e.dpo_count for e in exports)
    cum_rl = sum(e.rubric_rl_count for e in exports)

    return {
        "proposals_count": len(proposals),
        "gates_count": len(gates),
        "exports_count": len(exports),
        "cumulative_sft_samples": cum_sft,
        "cumulative_dpo_pairs": cum_dpo,
        "cumulative_rubric_rl_items": cum_rl,
        "latest_gate_id": gates[0].gate_id if gates else None,
        "latest_gate_status": gates[0].gate_status if gates else None,
        "latest_export_id": exports[0].export_id if exports else None,
        "proposals": [p.model_dump() for p in proposals],
        "gates": [g.model_dump() for g in gates],
        "exports": [e.model_dump() for e in exports],
    }


def get_gate_detail(config: AppConfig, gate_id: str) -> Optional[dict[str, Any]]:
    gate_dir = config.gates_dir / gate_id
    if not gate_dir.is_dir() or not (gate_dir / "gate_report.json").is_file():
        return None
    report = load_gate_report(gate_dir)
    return {
        "report": report.model_dump(),
        "has_md_report": (gate_dir / "gate_report.md").is_file(),
    }


def get_export_detail(
    config: AppConfig,
    export_id: str,
    *,
    sft_limit: int = 12,
    dpo_limit: int = 12,
) -> Optional[dict[str, Any]]:
    export_dir = config.training_exports_dir / export_id
    if not export_dir.is_dir() or not (export_dir / "manifest.json").is_file():
        return None
    return get_training_export_samples(export_dir, sft_limit=sft_limit, dpo_limit=dpo_limit)


def _select_eval_summary_for_cycle(
    config: AppConfig,
    *,
    version: str,
    eval_report: Optional[EvalRunReport] = None,
    eval_candidate_id: Optional[str] = None,
) -> tuple[Optional[EvalRunReport], Optional[Any]]:
    """Pick the best matching M4 CandidateEvalSummary for a CycleSnapshot."""
    report = eval_report
    if report is None:
        runs = list_eval_runs(config.eval_runs_dir)
        if not runs:
            return None, None
        # Prefer the latest run that evaluated a profile matching `version`, else latest run overall
        matching_profile = [
            r
            for r in runs
            if any(c.profile_version == version for c in r.candidates)
        ]
        if matching_profile:
            report = matching_profile[-1]
        else:
            matching_src = [r for r in runs if r.source_trace_version == version]
            report = matching_src[-1] if matching_src else runs[-1]

    if not report.candidate_summaries:
        return report, None

    if eval_candidate_id:
        for cs in report.candidate_summaries:
            if cs.candidate_id == eval_candidate_id or cs.model == eval_candidate_id:
                return report, cs

    for cs in report.candidate_summaries:
        if cs.profile_version == version:
            return report, cs

    # For v1_baseline default to deepseek-chat (source_agent) if present, else first candidate
    source_model = config.roles.source_agent.model
    for cs in report.candidate_summaries:
        if cs.model == source_model:
            return report, cs
    return report, report.candidate_summaries[0]


def build_cycle_snapshot_from_artifacts(
    config: AppConfig,
    *,
    cycle_id: int = 1,
    version: str = "v1_baseline",
    run_mode: RunMode = "full",
    optimization_summary: str = "",
    eval_report: Optional[EvalRunReport] = None,
    eval_candidate_id: Optional[str] = None,
) -> CycleSnapshot:
    """Aggregate current M1/M2/M3/M4 (and future M5) artifacts into a CycleSnapshot."""
    trace_summary = summarize_trace_corpus(config, version=version)
    mining = load_mining_artifacts(config)
    benchmarks = load_benchmark_artifacts(config)
    selected_eval, selected_summary = _select_eval_summary_for_cycle(
        config,
        version=version,
        eval_report=eval_report,
        eval_candidate_id=eval_candidate_id,
    )

    sessions = trace_summary["sessions"]
    task_ids = sorted({s["task_id"] for s in sessions})
    model = (
        selected_summary.model
        if selected_summary is not None
        else (sessions[0]["model"] if sessions else config.get_role("source_agent").model)
    )

    # Confirmed events across mining reports + best Anchor-and-Confirm yield from efficiency runs
    confirmed_events_total = sum(
        r["summary"]["confirmed_count"] for r in mining["mining_reports"]
    )
    anchor_yield: Optional[float] = None
    if mining["efficiency_reports"]:
        latest_eff = mining["efficiency_reports"][-1]["report"]
        for st in latest_eff.get("strategies", []):
            if st.get("strategy") == "anchor_and_confirm":
                anchor_yield = st.get("confirmed_per_10k_tokens")
                break

    total_usage = TokenUsage.model_validate(trace_summary["total_usage"])
    for r in mining["mining_reports"]:
        u = TokenUsage.model_validate(r["summary"]["total_usage"])
        total_usage = total_usage.add(u)
    if selected_eval is not None:
        total_usage = total_usage.add(selected_eval.total_usage)

    catalog_count = len(mining["catalog_specs"])
    synth_count = len(mining["synthesized_specs"])
    version_bm_instances = sum(
        s["manifest"]["instance_count"]
        for s in benchmarks["suites"]
        if s["manifest"].get("source_trace_version") == version
    )
    cumulative_bm_instances = benchmarks["total_instances"]

    overall_pass_rate: Optional[float] = None
    frame_scores: dict[str, float] = {}
    spec_pass_rates: dict[str, float] = {}
    failure_attribution: dict[str, int] = {}
    if selected_summary is not None:
        overall_pass_rate = selected_summary.overall_pass_rate
        frame_scores = {
            fr: float(fm["pass_rate"])
            for fr, fm in selected_summary.frame_metrics.items()
        }
        spec_pass_rates = {
            sid: float(sm["pass_rate"])
            for sid, sm in selected_summary.spec_metrics.items()
        }
        failure_attribution = {
            k: int(v) for k, v in selected_summary.failure_attribution.items()
        }

    if optimization_summary:
        summary_text = optimization_summary
    elif selected_summary is not None and selected_eval is not None:
        summary_text = (
            f"M4 evaluated {selected_summary.label} on {selected_summary.total_instances} instances: "
            f"{selected_summary.overall_pass_rate * 100:.1f}% pass (mean {selected_summary.mean_score:.2f}/5)"
        )
    elif cycle_id == 1 and version == "v1_baseline" and cumulative_bm_instances == 0:
        summary_text = "M1/M2 Baseline: 24-task corpus + 6 catalog specs + 1 synthesized Windows POSIX spec"
    elif cumulative_bm_instances > 0:
        summary_text = (
            f"Cycle #{cycle_id} ({version}): {benchmarks['benchmarks_count']} benchmarks / {cumulative_bm_instances} instances"
        )
    else:
        summary_text = f"Cycle #{cycle_id} ({version}, {run_mode})"

    meta: dict[str, Any] = {
        "secret_audit_passed": trace_summary["secret_audit_passed"],
        "efficiency_runs_count": len(mining["efficiency_reports"]),
        "benchmarks_count": benchmarks["benchmarks_count"],
    }
    if selected_eval is not None and selected_summary is not None:
        meta["eval_run_id"] = selected_eval.run_id
        meta["eval_candidate_id"] = selected_summary.candidate_id
        meta["eval_mean_score"] = selected_summary.mean_score

    # Pull M5 exports & latest matching gate report if available
    all_exports = list_training_exports(config.training_exports_dir)
    cum_sft = sum(e.sft_count for e in all_exports)
    cum_dpo = sum(e.dpo_count for e in all_exports)
    latest_export = all_exports[-1] if all_exports else None

    all_gates = list_gate_reports(config.gates_dir)
    matching_gate = next(
        (g for g in reversed(all_gates) if g.candidate_version == version),
        None,
    )
    resolved_gate_status = (
        matching_gate.gate_status
        if matching_gate is not None
        else ("baseline" if cycle_id == 1 else "pending")
    )
    if matching_gate is not None:
        meta["gate_id"] = matching_gate.gate_id
        meta["delta_pass_rate"] = matching_gate.overall_delta_pass_rate

    return CycleSnapshot(
        cycle_id=cycle_id,
        version=version,
        run_mode=run_mode,
        task_ids=task_ids,
        model=model,
        sessions_collected=trace_summary["sessions_count"],
        total_events=trace_summary["total_events"],
        total_tool_calls=trace_summary["total_tool_calls"],
        total_tool_errors=trace_summary["total_tool_errors"],
        total_redactions=trace_summary["total_redactions"],
        specs_count=catalog_count + synth_count,
        synthesized_specs_count=synth_count,
        mining_runs_count=len(mining["mining_reports"]),
        confirmed_events_count=confirmed_events_total,
        anchor_yield_per_10k=anchor_yield,
        benchmark_instances_count=version_bm_instances or cumulative_bm_instances,
        cumulative_benchmark_instances=cumulative_bm_instances,
        overall_pass_rate=overall_pass_rate,
        frame_scores=frame_scores,
        spec_pass_rates=spec_pass_rates,
        failure_attribution=failure_attribution,
        gate_status=resolved_gate_status,
        sft_samples_count=latest_export.sft_count if latest_export else 0,
        dpo_pairs_count=latest_export.dpo_count if latest_export else 0,
        cumulative_sft_samples=cum_sft,
        cumulative_dpo_pairs=cum_dpo,
        optimization_summary=summary_text,
        total_usage=total_usage,
        metadata=meta,
    )


def ensure_initial_cycle(
    config: AppConfig,
    cycle_store: CycleStore,
) -> list[CycleSnapshot]:
    """Bootstrap Cycle 1 from existing `v1_baseline` artifacts if `cycles.jsonl` is empty."""
    existing = cycle_store.list_cycles()
    if existing:
        return existing

    versions = list_trace_versions(config.traces_dir)
    if not versions:
        return []

    initial_ver = "v1_baseline" if "v1_baseline" in versions else versions[0]
    snap = build_cycle_snapshot_from_artifacts(
        config,
        cycle_id=1,
        version=initial_ver,
        run_mode="full" if len(load_traces_dir(config.traces_dir / initial_ver)) >= 12 else "fast_demo",
    )
    cycle_store.append_cycle(snap)
    return [snap]


def compute_flywheel_stages(
    config: AppConfig,
    *,
    active_stages: Optional[set[str]] = None,
    version: str = "v1_baseline",
) -> list[dict[str, Any]]:
    """Compute live status for the 5-stage flywheel pipeline (M1 -> M5)."""
    active = active_stages or set()
    trace_summary = summarize_trace_corpus(config, version=version)
    mining = load_mining_artifacts(config)

    m1_status = (
        "running"
        if "m1_collect" in active
        else ("completed" if trace_summary["sessions_count"] > 0 else "ready")
    )
    m2_status = (
        "running"
        if ("m2_mine" in active or "m2_efficiency" in active)
        else (
            "completed"
            if (mining["mining_reports"] or mining["efficiency_reports"])
            else "ready"
        )
    )

    benchmarks = load_benchmark_artifacts(config)
    benchmarks_exist = benchmarks["benchmarks_count"] > 0
    evals = load_eval_artifacts(config)
    evals_exist = evals["eval_runs_count"] > 0
    m4_metric = "就绪 · 可触发评测"
    if evals_exist:
        latest_run = evals["runs"][0]
        parts = [
            f"{cs['candidate_id']} {cs['overall_pass_rate'] * 100:.0f}%"
            for cs in latest_run.get("candidate_summaries", [])[:2]
        ]
        m4_metric = (
            f"{evals['eval_runs_count']} 轮 · " + " vs ".join(parts)
            if parts
            else f"{evals['eval_runs_count']} 轮评测"
        )
    flywheel = load_flywheel_artifacts(config)
    m5_done = flywheel["gates_count"] > 0 or flywheel["exports_count"] > 0
    if flywheel["gates_count"] > 0:
        latest_g = flywheel["gates"][0]
        g_badge = "PASS" if latest_g["gate_status"] == "pass" else "FAIL"
        m5_metric = (
            f"Gate {g_badge} ({latest_g['overall_delta_pass_rate']*100:+.1f}pp) · "
            f"{flywheel['cumulative_sft_samples']} SFT / {flywheel['cumulative_dpo_pairs']} DPO"
        )
    elif flywheel["exports_count"] > 0:
        m5_metric = (
            f"{flywheel['cumulative_sft_samples']} SFT / {flywheel['cumulative_dpo_pairs']} DPO · "
            f"{flywheel['proposals_count']} 草案"
        )
    elif flywheel["proposals_count"] > 0:
        m5_metric = f"{flywheel['proposals_count']} 份优化草案待验收"
    else:
        m5_metric = "就绪 · 可自动起草与门禁"

    return [
        {
            "id": "m1",
            "stage_key": "m1_collect",
            "title": "M1 轨迹采集",
            "subtitle": "真实沙箱 Agent + 脱敏 Trace",
            "status": m1_status,
            "metric_label": f"{trace_summary['sessions_count']} 条会话 · {trace_summary['total_events']} 事件",
        },
        {
            "id": "m2",
            "stage_key": "m2_mine",
            "title": "M2 行为挖掘",
            "subtitle": "Anchor-and-Confirm + 锚点合成",
            "status": m2_status,
            "metric_label": (
                f"{len(mining['catalog_specs'])}+{len(mining['synthesized_specs'])} 规范 · "
                f"{len(mining['mining_reports'])} 挖掘 / {len(mining['efficiency_reports'])} 效率实验"
            ),
        },
        {
            "id": "m3",
            "stage_key": "m3_build",
            "title": "M3 决策点造榜",
            "subtitle": "三帧截断 · 去思维链 Benchmark",
            "status": "running" if "m3_build" in active else ("completed" if benchmarks_exist else "ready"),
            "metric_label": (
                f"{benchmarks['benchmarks_count']} 个基准 · {benchmarks['total_instances']} 道考题"
                if benchmarks_exist
                else "就绪 · 可触发造榜"
            ),
        },
        {
            "id": "m4",
            "stage_key": "m4_eval",
            "title": "M4 裁判团评测",
            "subtitle": "防偏置打分 · 失败归因诊断",
            "status": "running" if "m4_eval" in active else ("completed" if evals_exist else "ready"),
            "metric_label": m4_metric,
        },
        {
            "id": "m5",
            "stage_key": "m5_gate",
            "title": "M5 闭环进化",
            "subtitle": "半自动护栏微调 · 门禁 & SFT/DPO",
            "status": (
                "running"
                if ("m5_improve" in active or "m5_gate" in active)
                else ("completed" if m5_done else "ready")
            ),
            "metric_label": m5_metric,
        },
    ]
