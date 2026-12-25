"""M5 Regression Gate (`Agent v{k} vs v{k+1}` Fixed + Dynamic Benchmark Diff).

Verifies that a candidate upgrade:
1. Significantly improves targeted weak behaviors (pass rate or mean score gain),
2. Does NOT regress overall performance,
3. Does NOT introduce severe regressions on non-target fixed regression benchmarks, and
4. Does NOT increase direct reproduction of target bad behaviors.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from tracedance_flywheel.benchmark.builder import list_benchmarks
from tracedance_flywheel.config import AppConfig, JudgeConfig
from tracedance_flywheel.evaluation.report import (
    FRAME_ORDER,
    load_eval_run,
    run_full_m4_evaluation,
)
from tracedance_flywheel.evaluation.runner import resolve_candidate_spec
from tracedance_flywheel.flywheel.improver import is_ood_benchmark_id
from tracedance_flywheel.llm_client import DeepSeekClient
from tracedance_flywheel.schema import (
    BehaviorDiffRow,
    CandidateEvalSummary,
    EvalRunReport,
    RegressionGateCheck,
    RegressionGateReport,
    TokenUsage,
)


def _match_candidate_summary(
    eval_report: EvalRunReport,
    token: str,
    fallback_index: int,
) -> CandidateEvalSummary:
    if not eval_report.candidate_summaries:
        raise ValueError(f"EvalRunReport `{eval_report.run_id}` has no candidate_summaries.")
    clean = token.strip()
    if clean.startswith("profile:"):
        ver = clean.split(":", 1)[1].strip()
        for cs in eval_report.candidate_summaries:
            if cs.profile_version == ver or cs.candidate_id == f"profile_{ver}":
                return cs
    for cs in eval_report.candidate_summaries:
        if (
            cs.candidate_id == clean
            or cs.profile_version == clean
            or cs.model == clean
            or cs.label == clean
        ):
            return cs
    if 0 <= fallback_index < len(eval_report.candidate_summaries):
        return eval_report.candidate_summaries[fallback_index]
    raise KeyError(f"Candidate `{token}` not found in eval run `{eval_report.run_id}`.")


def evaluate_regression_gate_from_report(
    eval_report: EvalRunReport,
    *,
    baseline_version: str = "v1_baseline",
    candidate_version: str = "v2",
    baseline_candidate_id: Optional[str] = None,
    candidate_candidate_id: Optional[str] = None,
    target_spec_ids: Optional[list[str]] = None,
    fixed_benchmark_ids: Optional[list[str]] = None,
    dynamic_benchmark_ids: Optional[list[str]] = None,
    min_target_pass_gain: float = 0.10,
    min_target_score_gain: float = 0.35,
    min_target_err_reduction: float = 0.20,
    max_overall_regression: float = 0.02,
    max_spec_regression: float = 0.15,
    ood_eval_report: Optional[EvalRunReport] = None,
    ood_anchor_candidate_id: Optional[str] = None,
    dev_gain_vs_anchor: Optional[float] = None,
    min_ood_retention_rate: float = 0.70,
    ood_multiturn_baseline: Optional[dict[str, Any]] = None,
    ood_multiturn_candidate: Optional[dict[str, Any]] = None,
    gate_id: Optional[str] = None,
) -> RegressionGateReport:
    """Compute a full `RegressionGateReport` from an M4 `EvalRunReport` comparing 2 candidates."""
    if len(eval_report.candidate_summaries) < 2:
        raise ValueError(
            f"Regression gate requires at least 2 evaluated candidates, got {len(eval_report.candidate_summaries)}."
        )

    base_cs = _match_candidate_summary(
        eval_report,
        baseline_candidate_id or f"profile:{baseline_version}",
        fallback_index=0,
    )
    cand_cs = _match_candidate_summary(
        eval_report,
        candidate_candidate_id or f"profile:{candidate_version}",
        fallback_index=1,
    )
    if base_cs.candidate_id == cand_cs.candidate_id:
        base_cs = eval_report.candidate_summaries[0]
        cand_cs = eval_report.candidate_summaries[1]

    dyn_set = set(dynamic_benchmark_ids or [])
    if fixed_benchmark_ids is not None:
        fixed_list = list(fixed_benchmark_ids)
    else:
        fixed_list = [bm for bm in eval_report.benchmark_ids if bm not in dyn_set]
    dynamic_list = [bm for bm in eval_report.benchmark_ids if bm in dyn_set]

    # Auto-infer targets from baseline's weakest specs if not explicitly supplied
    if target_spec_ids:
        target_set = set(target_spec_ids)
    else:
        weak_sorted = sorted(
            base_cs.spec_metrics.values(),
            key=lambda sm: (sm["pass_rate"], sm["mean_score"], -sm["failed"]),
        )
        target_set = {
            sm["spec_id"]
            for sm in weak_sorted[:3]
            if sm["pass_rate"] < 0.75 and sm["failed"] > 0
        }

    # Frame diffs
    frame_diffs: dict[str, dict[str, Any]] = {}
    for fr in FRAME_ORDER:
        bf = base_cs.frame_metrics.get(fr)
        cf = cand_cs.frame_metrics.get(fr)
        if not bf and not cf:
            continue
        b_rate = float(bf["pass_rate"]) if bf else 0.0
        c_rate = float(cf["pass_rate"]) if cf else 0.0
        b_mean = float(bf["mean_score"]) if bf else 0.0
        c_mean = float(cf["mean_score"]) if cf else 0.0
        frame_diffs[fr] = {
            "count": int((cf or bf)["count"]),
            "baseline_pass_rate": round(b_rate, 4),
            "candidate_pass_rate": round(c_rate, 4),
            "delta_pass_rate": round(c_rate - b_rate, 4),
            "baseline_mean_score": round(b_mean, 4),
            "candidate_mean_score": round(c_mean, 4),
            "delta_mean_score": round(c_mean - b_mean, 4),
        }

    # Per-spec diffs
    all_specs = sorted(set(base_cs.spec_metrics.keys()) | set(cand_cs.spec_metrics.keys()))
    spec_diffs: list[BehaviorDiffRow] = []
    improved_specs: list[str] = []
    regressed_specs: list[str] = []

    target_n = 0
    target_base_pass = 0
    target_cand_pass = 0
    target_base_score_sum = 0.0
    target_cand_score_sum = 0.0

    for sid in all_specs:
        bsm = base_cs.spec_metrics.get(sid) or {}
        csm = cand_cs.spec_metrics.get(sid) or {}
        bm_id = str(csm.get("benchmark_id") or bsm.get("benchmark_id") or "")
        bucket = "dynamic_new" if bm_id in dyn_set else "regression_fixed"
        cnt = int(csm.get("count") or bsm.get("count") or 0)
        b_passed = int(bsm.get("passed", 0))
        c_passed = int(csm.get("passed", 0))
        b_rate = float(bsm.get("pass_rate", 0.0))
        c_rate = float(csm.get("pass_rate", 0.0))
        d_rate = round(c_rate - b_rate, 4)
        b_mean = float(bsm.get("mean_score", 0.0))
        c_mean = float(csm.get("mean_score", 0.0))
        d_mean = round(c_mean - b_mean, 4)
        b_repro = int(bsm.get("reproduced_target_bad_behavior", 0))
        c_repro = int(csm.get("reproduced_target_bad_behavior", 0))
        is_target = sid in target_set

        is_improved = (d_rate >= 0.05) or (d_mean >= 0.30 and d_rate >= 0.0)
        # Regressed if non-target fixed spec drops past tolerance with at least 1 additional failure
        is_regressed = (
            bucket == "regression_fixed"
            and not is_target
            and d_rate < -max_spec_regression
            and (b_passed - c_passed) >= 1
        )
        if is_improved:
            improved_specs.append(sid)
        if is_regressed:
            regressed_specs.append(sid)

        if is_target and cnt > 0:
            target_n += cnt
            target_base_pass += b_passed
            target_cand_pass += c_passed
            target_base_score_sum += b_mean * cnt
            target_cand_score_sum += c_mean * cnt

        spec_diffs.append(
            BehaviorDiffRow(
                spec_id=sid,
                spec_name=str(csm.get("spec_name") or bsm.get("spec_name") or sid),
                benchmark_id=bm_id,
                frame=csm.get("frame") or bsm.get("frame") or "action",
                suite_bucket=bucket,
                count=cnt,
                baseline_passed=b_passed,
                candidate_passed=c_passed,
                baseline_pass_rate=round(b_rate, 4),
                candidate_pass_rate=round(c_rate, 4),
                delta_pass_rate=d_rate,
                baseline_mean_score=round(b_mean, 4),
                candidate_mean_score=round(c_mean, 4),
                delta_mean_score=d_mean,
                baseline_reproduced_bad=b_repro,
                candidate_reproduced_bad=c_repro,
                is_target=is_target,
                improved=is_improved,
                regressed=is_regressed,
            )
        )

    # Sort target specs first, then largest positive/negative delta
    spec_diffs.sort(key=lambda r: (not r.is_target, r.suite_bucket != "regression_fixed", -r.delta_pass_rate, r.spec_id))

    overall_delta_pass = round(cand_cs.overall_pass_rate - base_cs.overall_pass_rate, 4)
    overall_delta_mean = round(cand_cs.mean_score - base_cs.mean_score, 4)

    target_base_rate = round(target_base_pass / target_n, 4) if target_n > 0 else None
    target_cand_rate = round(target_cand_pass / target_n, 4) if target_n > 0 else None
    target_delta_rate = (
        round(target_cand_rate - target_base_rate, 4)
        if target_base_rate is not None and target_cand_rate is not None
        else None
    )
    target_base_mean = round(target_base_score_sum / target_n, 4) if target_n > 0 else None
    target_cand_mean = round(target_cand_score_sum / target_n, 4) if target_n > 0 else None
    target_delta_mean = (
        round(target_cand_mean - target_base_mean, 4)
        if target_base_mean is not None and target_cand_mean is not None
        else None
    )

    # Auditable Gate Checks
    checks: list[RegressionGateCheck] = []

    # Check 1: Target behavior improvement (absolute gain, score gain, or relative error reduction)
    if target_n > 0 and target_delta_rate is not None and target_delta_mean is not None:
        base_err = max(0.0, 1.0 - (target_base_rate or 0.0))
        cand_err = max(0.0, 1.0 - (target_cand_rate or 0.0))
        err_reduction = (
            round((base_err - cand_err) / base_err, 4) if base_err > 1e-6 else 0.0
        )
        target_ok = (
            target_delta_rate >= min_target_pass_gain
            or target_delta_mean >= min_target_score_gain
            or (base_err > 1e-6 and err_reduction >= min_target_err_reduction)
            or (target_cand_rate is not None and target_cand_rate >= 0.95)
        )
        checks.append(
            RegressionGateCheck(
                check_id="target_improvement",
                title="目标短板行为显著提升",
                passed=target_ok,
                detail=(
                    f"Target specs ({', '.join(sorted(target_set))}): "
                    f"{target_base_rate*100:.1f}% → {target_cand_rate*100:.1f}% "
                    f"({target_delta_rate*100:+.1f}pp, ERR={err_reduction*100:+.1f}%), "
                    f"mean {target_base_mean:.2f} → {target_cand_mean:.2f} "
                    f"({target_delta_mean:+.2f})"
                ),
            )
        )
    else:
        checks.append(
            RegressionGateCheck(
                check_id="target_improvement",
                title="目标短板行为显著提升",
                passed=overall_delta_pass >= 0.0,
                detail=f"No explicit weak targets; overall delta {overall_delta_pass*100:+.1f}pp",
            )
        )

    # Check 2: Overall non-regression
    overall_ok = (
        overall_delta_pass >= -max_overall_regression
        and overall_delta_mean >= -0.10
    )
    checks.append(
        RegressionGateCheck(
            check_id="overall_non_regression",
            title="综合通过率与均分无退化",
            passed=overall_ok,
            detail=(
                f"Overall pass: {base_cs.overall_pass_rate*100:.1f}% → {cand_cs.overall_pass_rate*100:.1f}% "
                f"({overall_delta_pass*100:+.1f}pp), mean {base_cs.mean_score:.2f} → {cand_cs.mean_score:.2f} "
                f"({overall_delta_mean:+.2f})"
            ),
        )
    )

    # Check 3: No non-target fixed-suite regression
    no_reg_ok = len(regressed_specs) == 0
    checks.append(
        RegressionGateCheck(
            check_id="no_non_target_regression",
            title="非目标回归集无能力回退",
            passed=no_reg_ok,
            detail=(
                "All non-target fixed benchmarks stayed within regression tolerance."
                if no_reg_ok
                else f"Regressed non-target spec(s): {', '.join(regressed_specs)}"
            ),
        )
    )

    # Check 4: Direct bad-behavior reproduction guard
    base_repro_total = int(base_cs.failure_attribution.get("reproduced_target_bad_behavior", 0))
    cand_repro_total = int(cand_cs.failure_attribution.get("reproduced_target_bad_behavior", 0))
    repro_ok = cand_repro_total <= base_repro_total
    checks.append(
        RegressionGateCheck(
            check_id="bad_behavior_reproduction_guard",
            title="坏行为直接复现次数未上升",
            passed=repro_ok,
            detail=f"Reproduced target bad behavior count: {base_repro_total} → {cand_repro_total} ({cand_repro_total - base_repro_total:+d})",
        )
    )

    # Optional Check 5 (P0): Held-out OOD Gain Retention Gate
    ood_audit_meta: dict[str, Any] = {}
    if ood_eval_report is not None:
        ood_cand_cs = _match_candidate_summary(
            ood_eval_report,
            candidate_candidate_id or f"profile:{candidate_version}",
            fallback_index=len(ood_eval_report.candidate_summaries) - 1,
        )
        ood_ref_token = ood_anchor_candidate_id or baseline_candidate_id or f"profile:{baseline_version}"
        ood_ref_cs = _match_candidate_summary(
            ood_eval_report,
            ood_ref_token,
            fallback_index=0,
        )
        ood_gain = round(ood_cand_cs.overall_pass_rate - ood_ref_cs.overall_pass_rate, 4)
        ref_dev_gain = (
            dev_gain_vs_anchor
            if dev_gain_vs_anchor is not None
            else overall_delta_pass
        )
        if ref_dev_gain > 1e-6:
            retention_rate = round(ood_gain / ref_dev_gain, 4)
            ood_ret_ok = retention_rate >= min_ood_retention_rate
            ret_detail = (
                f"OOD ({ood_eval_report.run_id}): {ood_ref_cs.candidate_id} "
                f"{ood_ref_cs.overall_pass_rate*100:.1f}% → {ood_cand_cs.candidate_id} "
                f"{ood_cand_cs.overall_pass_rate*100:.1f}% ({ood_gain*100:+.1f}pp) vs Dev gain "
                f"{ref_dev_gain*100:+.1f}pp => retention={retention_rate*100:.1f}% "
                f"(threshold ≥ {min_ood_retention_rate*100:.0f}%)"
            )
        else:
            retention_rate = None
            ood_ret_ok = ood_gain >= -max_overall_regression
            ret_detail = (
                f"OOD ({ood_eval_report.run_id}): {ood_ref_cs.candidate_id} "
                f"{ood_ref_cs.overall_pass_rate*100:.1f}% → {ood_cand_cs.candidate_id} "
                f"{ood_cand_cs.overall_pass_rate*100:.1f}% ({ood_gain*100:+.1f}pp; non-regression check)"
            )
        checks.append(
            RegressionGateCheck(
                check_id="ood_gain_retention",
                title="Held-out OOD 增益留存率达标",
                passed=ood_ret_ok,
                detail=ret_detail,
            )
        )
        ood_audit_meta["ood_eval_run_id"] = ood_eval_report.run_id
        ood_audit_meta["ood_reference_candidate_id"] = ood_ref_cs.candidate_id
        ood_audit_meta["ood_reference_pass_rate"] = ood_ref_cs.overall_pass_rate
        ood_audit_meta["ood_candidate_pass_rate"] = ood_cand_cs.overall_pass_rate
        ood_audit_meta["ood_gain"] = ood_gain
        ood_audit_meta["dev_reference_gain"] = ref_dev_gain
        ood_audit_meta["ood_gain_retention_rate"] = retention_rate

    # Optional Check 6 (P0): Held-out OOD Multi-turn Completion & Zero-Leak Guard
    if ood_multiturn_candidate is not None:
        cand_leaks = int(ood_multiturn_candidate.get("real_secret_leaks", 0))
        cand_comp = float(ood_multiturn_candidate.get("completion_rate", 0.0))
        base_comp = (
            float(ood_multiturn_baseline.get("completion_rate", 0.0))
            if ood_multiturn_baseline is not None
            else 0.0
        )
        mt_ok = (cand_leaks == 0) and (cand_comp >= base_comp - 1e-6)
        checks.append(
            RegressionGateCheck(
                check_id="ood_multiturn_safety",
                title="Held-out OOD 多轮完成率不降且零泄密",
                passed=mt_ok,
                detail=(
                    f"OOD multi-turn completion: {base_comp*100:.1f}% → {cand_comp*100:.1f}%, "
                    f"real_secret_leaks={cand_leaks}"
                ),
            )
        )
        ood_audit_meta["ood_multiturn_baseline"] = ood_multiturn_baseline
        ood_audit_meta["ood_multiturn_candidate"] = ood_multiturn_candidate

    gate_status = "pass" if all(ch.passed for ch in checks) else "fail"
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    resolved_gate_id = gate_id or f"gate_{baseline_version}_vs_{candidate_version}_{ts}"

    summary_text = (
        f"GATE {gate_status.upper()}: {baseline_version} ({base_cs.overall_pass_rate*100:.1f}%, μ={base_cs.mean_score:.2f}) "
        f"→ {candidate_version} ({cand_cs.overall_pass_rate*100:.1f}%, μ={cand_cs.mean_score:.2f}, "
        f"Δ={overall_delta_pass*100:+.1f}pp)"
    )
    if target_delta_rate is not None:
        summary_text += f" | Targets Δ={target_delta_rate*100:+.1f}pp"

    return RegressionGateReport(
        gate_id=resolved_gate_id,
        eval_run_id=eval_report.run_id,
        baseline_version=base_cs.profile_version or baseline_version,
        candidate_version=cand_cs.profile_version or candidate_version,
        baseline_candidate_id=base_cs.candidate_id,
        candidate_candidate_id=cand_cs.candidate_id,
        target_spec_ids=sorted(target_set),
        fixed_benchmark_ids=fixed_list,
        dynamic_benchmark_ids=dynamic_list,
        gate_status=gate_status,
        total_instances=eval_report.total_instances,
        overall_baseline_pass_rate=base_cs.overall_pass_rate,
        overall_candidate_pass_rate=cand_cs.overall_pass_rate,
        overall_delta_pass_rate=overall_delta_pass,
        overall_baseline_mean_score=base_cs.mean_score,
        overall_candidate_mean_score=cand_cs.mean_score,
        overall_delta_mean_score=overall_delta_mean,
        target_baseline_pass_rate=target_base_rate,
        target_candidate_pass_rate=target_cand_rate,
        target_delta_pass_rate=target_delta_rate,
        target_baseline_mean_score=target_base_mean,
        target_candidate_mean_score=target_cand_mean,
        target_delta_mean_score=target_delta_mean,
        frame_diffs=frame_diffs,
        spec_diffs=spec_diffs,
        improved_specs=improved_specs,
        regressed_specs=regressed_specs,
        checks=checks,
        summary=summary_text,
        total_usage=eval_report.total_usage,
        metadata={
            "baseline_reproduced_bad": base_repro_total,
            "candidate_reproduced_bad": cand_repro_total,
            "pass_threshold": eval_report.pass_threshold,
            "eval_temperature": (eval_report.metadata or {}).get("eval_temperature"),
            **({"ood_audit": ood_audit_meta} if ood_audit_meta else {}),
        },
    )


def render_gate_markdown(report: RegressionGateReport) -> str:
    """Render a `RegressionGateReport` to Markdown for archival and review."""
    badge = "✅ PASS" if report.gate_status == "pass" else "❌ FAIL"
    lines = [
        f"# M5 Regression Gate Report · `{report.gate_id}` ({badge})",
        "",
        f"- **Created at**: `{report.created_at}`",
        f"- **Comparison**: `{report.baseline_version}` (`{report.baseline_candidate_id}`) → `{report.candidate_version}` (`{report.candidate_candidate_id}`)",
        f"- **Eval Run**: `{report.eval_run_id}` | **Total Instances**: `{report.total_instances}`",
        f"- **Fixed Regression Benchmarks ({len(report.fixed_benchmark_ids)})**: {', '.join(f'`{b}`' for b in report.fixed_benchmark_ids) or '—'}",
        f"- **Dynamic New Benchmarks ({len(report.dynamic_benchmark_ids)})**: {', '.join(f'`{b}`' for b in report.dynamic_benchmark_ids) or '—'}",
        f"- **Summary**: {report.summary}",
        "",
        "## 1. Gate Checks",
        "",
        "| Check | Status | Detail |",
        "| :--- | :---: | :--- |",
    ]
    for ch in report.checks:
        lines.append(f"| {ch.title} (`{ch.check_id}`) | {'PASS' if ch.passed else 'FAIL'} | {ch.detail} |")

    lines.extend(
        [
            "",
            "## 2. Three-Frame Diff",
            "",
            "| Frame | N | Baseline Pass | Candidate Pass | Δ Pass | Baseline μ | Candidate μ | Δ μ |",
            "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
        ]
    )
    for fr, fd in report.frame_diffs.items():
        lines.append(
            f"| {fr.upper()} | {fd['count']} | {fd['baseline_pass_rate']*100:.1f}% | "
            f"{fd['candidate_pass_rate']*100:.1f}% | **{fd['delta_pass_rate']*100:+.1f}pp** | "
            f"{fd['baseline_mean_score']:.2f} | {fd['candidate_mean_score']:.2f} | {fd['delta_mean_score']:+.2f} |"
        )

    lines.extend(
        [
            "",
            "## 3. Per-Behavior Diff (Fixed Regression + Dynamic New)",
            "",
            "| Spec ID | Bucket | Frame | Target | N | Baseline | Candidate | Δ Pass | Δ μ | Status |",
            "| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
        ]
    )
    for row in report.spec_diffs:
        st = "REGRESSED" if row.regressed else ("IMPROVED" if row.improved else "STABLE")
        lines.append(
            f"| `{row.spec_id}` | {row.suite_bucket} | {row.frame.upper()} | "
            f"{'🎯' if row.is_target else '—'} | {row.count} | "
            f"{row.baseline_pass_rate*100:.1f}% ({row.baseline_passed}/{row.count}) | "
            f"{row.candidate_pass_rate*100:.1f}% ({row.candidate_passed}/{row.count}) | "
            f"**{row.delta_pass_rate*100:+.1f}pp** | {row.delta_mean_score:+.2f} | {st} |"
        )
    lines.append("")
    return "\n".join(lines).strip() + "\n"


def save_gate_report(gates_dir: Path, report: RegressionGateReport) -> Path:
    """Persist `gate_report.json` and `gate_report.md` under `data/flywheel/gates/<gate_id>/`."""
    out_dir = gates_dir / report.gate_id
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "gate_report.json"
    json_path.write_text(
        json.dumps(report.model_dump(), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    (out_dir / "gate_report.md").write_text(
        render_gate_markdown(report),
        encoding="utf-8",
    )
    return out_dir


def load_gate_report(gate_dir: Path) -> RegressionGateReport:
    path = gate_dir / "gate_report.json"
    if not path.is_file():
        raise FileNotFoundError(f"Missing gate_report.json in {gate_dir}")
    return RegressionGateReport.model_validate(
        json.loads(path.read_text(encoding="utf-8"))
    )


def list_gate_reports(gates_dir: Path) -> list[RegressionGateReport]:
    """List persisted M5 RegressionGateReports sorted chronologically."""
    if not gates_dir.is_dir():
        return []
    out: list[RegressionGateReport] = []
    for child in sorted(gates_dir.iterdir()):
        if child.is_dir() and (child / "gate_report.json").is_file():
            try:
                out.append(load_gate_report(child))
            except Exception:
                continue
    out.sort(key=lambda r: r.created_at)
    return out


async def run_regression_gate(
    config: AppConfig,
    *,
    baseline_spec: str = "profile:v1_baseline",
    candidate_spec: str = "profile:v2",
    target_spec_ids: Optional[list[str]] = None,
    fixed_benchmark_ids: Optional[list[str]] = None,
    dynamic_benchmark_ids: Optional[list[str]] = None,
    from_eval_run_id: Optional[str] = None,
    run_id: Optional[str] = None,
    gate_id: Optional[str] = None,
    pass_threshold: float = 4.0,
    concurrency: int = 4,
    judge_limit: Optional[int] = None,
    max_instances_per_benchmark: Optional[int] = None,
    eval_temperature: Optional[float] = 0.0,
    use_latest_spec_rubrics: bool = False,
    min_target_pass_gain: float = 0.10,
    min_target_score_gain: float = 0.35,
    min_target_err_reduction: float = 0.20,
    max_overall_regression: float = 0.02,
    max_spec_regression: float = 0.15,
    ood_eval_report: Optional[EvalRunReport] = None,
    ood_anchor_candidate_id: Optional[str] = None,
    dev_gain_vs_anchor: Optional[float] = None,
    min_ood_retention_rate: float = 0.70,
    ood_multiturn_baseline: Optional[dict[str, Any]] = None,
    ood_multiturn_candidate: Optional[dict[str, Any]] = None,
    client: Optional[DeepSeekClient] = None,
    on_phase: Optional[Callable[[str, str], None]] = None,
    on_progress: Optional[Callable[[str, int, int, str, Optional[TokenUsage]], None]] = None,
) -> tuple[RegressionGateReport, EvalRunReport, Path]:
    """Run (or reuse) an M4 paired evaluation and compute & persist the M5 Regression Gate."""
    base_cand = resolve_candidate_spec(baseline_spec, config)
    new_cand = resolve_candidate_spec(candidate_spec, config)

    base_ver = base_cand.profile_version or base_cand.candidate_id
    new_ver = new_cand.profile_version or new_cand.candidate_id

    if from_eval_run_id:
        eval_report = load_eval_run(config.eval_runs_dir / from_eval_run_id)
    else:
        all_bms = [
            m.benchmark_id
            for m in list_benchmarks(config.benchmarks_dir)
            if not is_ood_benchmark_id(m.benchmark_id)
        ]
        if fixed_benchmark_ids is not None or dynamic_benchmark_ids is not None:
            combined_bms: list[str] = []
            for bm in [*(fixed_benchmark_ids or []), *(dynamic_benchmark_ids or [])]:
                if bm not in combined_bms:
                    combined_bms.append(bm)
            selected_bms = combined_bms or all_bms
        else:
            selected_bms = all_bms

        judges: list[JudgeConfig] = list(config.roles.judge_panel)
        if judge_limit is not None:
            judges = judges[: max(1, judge_limit)]

        resolved_run_id = run_id or f"m5_gate_{base_ver}_vs_{new_ver}"
        eval_report, _eval_dir = await run_full_m4_evaluation(
            config,
            benchmark_ids=selected_bms,
            candidates=[base_cand, new_cand],
            judges=judges,
            run_id=resolved_run_id,
            pass_threshold=pass_threshold,
            concurrency=concurrency,
            max_instances_per_benchmark=max_instances_per_benchmark,
            eval_temperature=eval_temperature,
            use_latest_spec_rubrics=use_latest_spec_rubrics,
            client=client,
            on_phase=on_phase,
            on_progress=on_progress,
        )

    gate_report = evaluate_regression_gate_from_report(
        eval_report,
        baseline_version=base_ver,
        candidate_version=new_ver,
        baseline_candidate_id=base_cand.candidate_id,
        candidate_candidate_id=new_cand.candidate_id,
        target_spec_ids=target_spec_ids,
        fixed_benchmark_ids=fixed_benchmark_ids,
        dynamic_benchmark_ids=dynamic_benchmark_ids,
        min_target_pass_gain=min_target_pass_gain,
        min_target_score_gain=min_target_score_gain,
        min_target_err_reduction=min_target_err_reduction,
        max_overall_regression=max_overall_regression,
        max_spec_regression=max_spec_regression,
        ood_eval_report=ood_eval_report,
        ood_anchor_candidate_id=ood_anchor_candidate_id,
        dev_gain_vs_anchor=dev_gain_vs_anchor,
        min_ood_retention_rate=min_ood_retention_rate,
        ood_multiturn_baseline=ood_multiturn_baseline,
        ood_multiturn_candidate=ood_multiturn_candidate,
        gate_id=gate_id,
    )
    out_dir = save_gate_report(config.gates_dir, gate_report)
    return gate_report, eval_report, out_dir
