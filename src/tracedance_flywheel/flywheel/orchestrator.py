"""M5 End-to-End Multi-Cycle Flywheel Orchestrator (Cycle #k -> #(k+1)).

Executes one complete closed-loop flywheel iteration:
1. Activate human-reviewed `AgentProfile` (`v{k+1}`)
2. M1: Collect real deployment traces (`fast_demo` 6-task, `full` 24-task, or `custom`)
3. M2 + M3 (optional): Mine newly collected traces for new/custom behaviors & build dynamic benchmarks
4. M4 + M5 Regression Gate: Evaluate `parent_version` vs `version` on fixed + dynamic benchmarks
5. M5 Training Data Export: Export SFT / DPO / Rubric-RL JSONL assets
6. Append new `CycleSnapshot` to `data/flywheel/cycles.jsonl` (auto-adding a point to Web UI charts!)
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from tracedance_flywheel.agent.recorder import load_traces_dir
from tracedance_flywheel.agent.runner import SYSTEM_PROMPT_V1_BASELINE, TaskRunner
from tracedance_flywheel.agent.sandbox import load_task_specs
from tracedance_flywheel.benchmark.builder import (
    build_benchmark_from_mining_report,
    list_benchmarks,
)
from tracedance_flywheel.config import AppConfig
from tracedance_flywheel.dashboard.presets import (
    ensure_baseline_profile,
    load_agent_profile,
    resolve_task_specs,
    save_agent_profile,
)
from tracedance_flywheel.dashboard.telemetry import CycleStore, FlywheelEventBus
from tracedance_flywheel.flywheel.data_exporter import (
    export_training_datasets,
    list_training_exports,
)
from tracedance_flywheel.flywheel.improver import (
    generate_improvement_proposal,
    is_ood_benchmark_id,
)
from tracedance_flywheel.flywheel.regression import run_regression_gate
from tracedance_flywheel.llm_client import DeepSeekClient
from tracedance_flywheel.mining.pipeline import run_mining_pipeline, save_mining_report
from tracedance_flywheel.schema import (
    CycleSnapshot,
    RunMode,
    SessionTrace,
    TokenUsage,
)


async def run_flywheel_cycle(
    config: AppConfig,
    *,
    version: str,
    parent_version: str = "v1_baseline",
    run_mode: RunMode = "fast_demo",
    custom_task_ids: Optional[list[str]] = None,
    mine_query: Optional[str] = None,
    mine_spec_id: Optional[str] = None,
    target_spec_ids: Optional[list[str]] = None,
    concurrency: int = 4,
    judge_limit: Optional[int] = None,
    max_instances_per_benchmark: Optional[int] = None,
    skip_m1: bool = False,
    skip_m2_m3: bool = False,
    auto_draft_next: bool = False,
    cycle_id: Optional[int] = None,
    event_bus: Optional[FlywheelEventBus] = None,
    cycle_store: Optional[CycleStore] = None,
    on_log: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """Run a full closed-loop M1 -> M2 -> M3 -> M4/Gate -> Export -> CycleSnapshot iteration."""
    bus = event_bus or FlywheelEventBus(
        events_path=config.events_jsonl_path,
        cycles_path=config.cycles_jsonl_path,
    )
    store = cycle_store or CycleStore(config.cycles_jsonl_path)
    resolved_cycle_id = cycle_id or store.next_cycle_id()

    def _emit(
        stage: Any,
        event_type: Any,
        msg: str,
        *,
        current: Optional[int] = None,
        total: Optional[int] = None,
        usage: Optional[TokenUsage] = None,
        payload: Optional[dict[str, Any]] = None,
    ) -> None:
        bus.emit(
            stage=stage,
            event_type=event_type,
            cycle_id=resolved_cycle_id,
            version=version,
            current=current,
            total=total,
            usage=usage,
            message=msg,
            payload=payload,
        )
        if on_log:
            on_log(msg)

    # 0. Ensure profiles exist and activate target version profile
    ensure_baseline_profile(config.agents_dir)
    profile = load_agent_profile(config.agents_dir, version)
    if profile is None:
        raise FileNotFoundError(
            f"AgentProfile `{version}` not found under {config.agents_dir}. "
            f"Run `tracedance improve` or save a draft in the Web Console first."
        )
    if profile.status == "draft":
        profile.status = "active"
        save_agent_profile(config.agents_dir, profile)

    # Snapshot existing Dev fixed benchmarks (strictly excluding read-only Held-out OOD suites)
    fixed_benchmark_ids = [
        m.benchmark_id
        for m in list_benchmarks(config.benchmarks_dir)
        if not is_ood_benchmark_id(m.benchmark_id)
    ]
    dynamic_benchmark_ids: list[str] = []
    cycle_usage = TokenUsage()

    # 1. M1: Collect fresh real deployment traces with the upgraded AgentProfile
    m1_traces: list[SessionTrace] = []
    if not skip_m1:
        all_tasks = load_task_specs(config.tasks_dir)
        selected_tasks = resolve_task_specs(
            all_tasks,
            mode=run_mode,
            custom_task_ids=custom_task_ids,
        )
        role_cfg = config.get_role(profile.role_name).model_copy()
        role_cfg.model = profile.model
        if profile.temperature is not None:
            role_cfg.temperature = profile.temperature

        _emit(
            "m1_collect",
            "stage_start",
            f"Cycle #{resolved_cycle_id} M1: Collecting {len(selected_tasks)} trace(s) for `{version}` ({run_mode}, model={role_cfg.model})",
            current=0,
            total=len(selected_tasks),
        )
        runner = TaskRunner(
            config=config,
            role_cfg=role_cfg,
            agent_version=version,
            system_prompt=profile.render_system_prompt() or SYSTEM_PROMPT_V1_BASELINE,
            concurrency=concurrency,
        )

        def _on_task(done: int, total: int, spec: Any, trace: SessionTrace) -> None:
            _emit(
                "m1_collect",
                "progress",
                f"[Cycle #{resolved_cycle_id} M1 {done}/{total}] {spec.task_id} -> {trace.status} (events={len(trace.events)})",
                current=done,
                total=total,
                usage=trace.total_usage,
            )

        m1_traces = await runner.run_batch(selected_tasks, on_task_complete=_on_task)
        m1_usage = TokenUsage()
        for tr in m1_traces:
            m1_usage = m1_usage.add(tr.total_usage)
        cycle_usage = cycle_usage.add(m1_usage)
        _emit(
            "m1_collect",
            "stage_complete",
            f"Cycle #{resolved_cycle_id} M1 complete: {len(m1_traces)} session(s), {m1_usage.total_tokens:,} tokens",
            current=len(m1_traces),
            total=len(selected_tasks),
            usage=m1_usage,
        )
    else:
        m1_traces = load_traces_dir(config.traces_dir / version)

    # 2. M2 + M3 (optional): Mine newly collected traces for new pitfalls & grow dynamic benchmarks
    mining_report_path: Optional[Path] = None
    if not skip_m2_m3 and (mine_query or mine_spec_id) and m1_traces:
        _emit(
            "m2_mine",
            "stage_start",
            f"Cycle #{resolved_cycle_id} M2: Mining {len(m1_traces)} trace(s) of `{version}` for: {mine_query or mine_spec_id}",
        )
        async with DeepSeekClient(config, max_concurrency=max(concurrency, 4)) as client:
            mine_report = await run_mining_pipeline(
                client,
                traces=m1_traces,
                query=mine_query,
                spec_id=mine_spec_id,
                specs_dir=config.specs_dir,
                max_rounds=4,
                min_confirmed_hits=2,
                max_confirm=12,
            )
        cycle_usage = cycle_usage.add(mine_report.total_usage)
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        mining_report_path = save_mining_report(
            mine_report,
            config.mining_runs_dir / f"cycle{resolved_cycle_id}_{version}_{ts}.json",
        )
        positives = [c for c in mine_report.confirmed_events if c.confirmed]
        _emit(
            "m2_mine",
            "stage_complete",
            f"Cycle #{resolved_cycle_id} M2 complete ({mine_report.mode}): hits={len(mine_report.candidate_hits)}, confirmed={len(positives)}",
            usage=mine_report.total_usage,
        )

        # Build dynamic benchmark(s) from confirmed hits if any
        if mine_report.specs and positives:
            _emit(
                "m3_build",
                "stage_start",
                f"Cycle #{resolved_cycle_id} M3: Cutting dynamic benchmark(s) from {len(positives)} confirmed hit(s)",
            )
            for sid in mine_report.spec_ids:
                try:
                    bm_manifest, _sp, _insts, _bm_dir = build_benchmark_from_mining_report(
                        report=mine_report,
                        traces=m1_traces,
                        benchmarks_dir=config.benchmarks_dir,
                        source_trace_version=version,
                        suite_version=f"v{resolved_cycle_id}",
                        spec_id_filter=sid,
                        only_confirmed=True,
                        mining_report_source=mining_report_path.name,
                    )
                    if bm_manifest.instance_count > 0:
                        dynamic_benchmark_ids.append(bm_manifest.benchmark_id)
                except Exception as exc:
                    _emit("m3_build", "log", f"Skipped dynamic cut for `{sid}`: {exc}")
            _emit(
                "m3_build",
                "stage_complete",
                f"Cycle #{resolved_cycle_id} M3 complete: built {len(dynamic_benchmark_ids)} dynamic benchmark(s): {dynamic_benchmark_ids}",
            )

    # 3. M4 + M5 Regression Gate: Compare parent_version vs version across fixed + dynamic benchmarks
    resolved_targets = target_spec_ids or (profile.metadata or {}).get("target_specs") or None
    _emit(
        "m5_gate",
        "stage_start",
        f"Cycle #{resolved_cycle_id} M5 Regression Gate: `profile:{parent_version}` vs `profile:{version}` "
        f"(fixed={len(fixed_benchmark_ids)}, dynamic={len(dynamic_benchmark_ids)})",
    )

    def _on_phase(phase: str, msg: str) -> None:
        _emit("m4_eval", "log", f"[Cycle #{resolved_cycle_id}/{phase}] {msg}")

    def _on_prog(phase: str, cur: int, tot: int, msg: str, u: Optional[TokenUsage]) -> None:
        _emit(
            "m4_eval",
            "progress",
            f"[Cycle #{resolved_cycle_id}/{phase}] {msg}",
            current=cur,
            total=tot,
            usage=u,
        )

    gate_report, eval_report, gate_dir = await run_regression_gate(
        config,
        baseline_spec=f"profile:{parent_version}",
        candidate_spec=f"profile:{version}",
        target_spec_ids=resolved_targets,
        fixed_benchmark_ids=fixed_benchmark_ids,
        dynamic_benchmark_ids=dynamic_benchmark_ids,
        run_id=f"cycle{resolved_cycle_id}_{parent_version}_vs_{version}",
        gate_id=f"cycle{resolved_cycle_id}_{parent_version}_vs_{version}",
        concurrency=concurrency,
        judge_limit=judge_limit,
        max_instances_per_benchmark=max_instances_per_benchmark,
        on_phase=_on_phase,
        on_progress=_on_prog,
    )
    cycle_usage = cycle_usage.add(eval_report.total_usage)
    _emit(
        "m5_gate",
        "stage_complete",
        f"Cycle #{resolved_cycle_id} Gate {gate_report.gate_status.upper()}: {gate_report.summary}",
        usage=eval_report.total_usage,
        payload={"gate_id": gate_report.gate_id, "gate_status": gate_report.gate_status},
    )

    # 4. M5 Training Data Export (SFT / DPO / Rubric-RL)
    export_manifest, export_dir = export_training_datasets(
        config,
        eval_reports=[eval_report],
        export_id=f"cycle{resolved_cycle_id}_{version}",
    )
    all_exports = list_training_exports(config.training_exports_dir)
    cum_sft = sum(e.sft_count for e in all_exports)
    cum_dpo = sum(e.dpo_count for e in all_exports)

    _emit(
        "m5_improve",
        "log",
        f"Cycle #{resolved_cycle_id} Training Export `{export_manifest.export_id}`: "
        f"SFT={export_manifest.sft_count} (cum {cum_sft}), DPO={export_manifest.dpo_count} (cum {cum_dpo}), "
        f"Rubric-RL={export_manifest.rubric_rl_count}",
    )

    # 5. Record CycleSnapshot so all Web Console charts auto-append a new X-axis data point
    from tracedance_flywheel.dashboard.data_loader import build_cycle_snapshot_from_artifacts

    opt_summary = (
        f"Gate {gate_report.gate_status.upper()} ({parent_version}→{version}): "
        f"{gate_report.overall_baseline_pass_rate*100:.1f}%→{gate_report.overall_candidate_pass_rate*100:.1f}% "
        f"({gate_report.overall_delta_pass_rate*100:+.1f}pp)"
    )
    if profile.changelog:
        opt_summary += f" · {profile.changelog[:90]}"

    snap: CycleSnapshot = build_cycle_snapshot_from_artifacts(
        config,
        cycle_id=resolved_cycle_id,
        version=version,
        run_mode=run_mode,
        optimization_summary=opt_summary,
        eval_report=eval_report,
        eval_candidate_id=gate_report.candidate_candidate_id,
    )
    snap.gate_status = gate_report.gate_status
    snap.sft_samples_count = export_manifest.sft_count
    snap.dpo_pairs_count = export_manifest.dpo_count
    snap.cumulative_sft_samples = cum_sft
    snap.cumulative_dpo_pairs = cum_dpo
    snap.metadata.update(
        {
            "parent_version": parent_version,
            "gate_id": gate_report.gate_id,
            "export_id": export_manifest.export_id,
            "delta_pass_rate": gate_report.overall_delta_pass_rate,
            "delta_mean_score": gate_report.overall_delta_mean_score,
            "target_spec_ids": gate_report.target_spec_ids,
            "dynamic_benchmark_ids": dynamic_benchmark_ids,
        }
    )
    store.append_cycle(snap, event_bus=bus)

    # 6. Optional: pre-draft the next version proposal for human review
    next_proposal_id: Optional[str] = None
    if auto_draft_next:
        proposal, _prop_path, _prof_path = await generate_improvement_proposal(
            config,
            eval_report=eval_report,
            baseline_version=version,
            baseline_candidate_id=gate_report.candidate_candidate_id,
        )
        next_proposal_id = proposal.proposal_id
        _emit(
            "m5_improve",
            "log",
            f"Auto-drafted next-cycle proposal `{proposal.proposal_id}` (`{version}` -> `{proposal.proposed_version}`)",
        )

    return {
        "cycle_id": resolved_cycle_id,
        "version": version,
        "parent_version": parent_version,
        "m1_sessions": len(m1_traces),
        "mining_report_path": str(mining_report_path) if mining_report_path else None,
        "dynamic_benchmark_ids": dynamic_benchmark_ids,
        "eval_run_id": eval_report.run_id,
        "gate_report": gate_report.model_dump(),
        "gate_dir": str(gate_dir),
        "export_manifest": export_manifest.model_dump(),
        "export_dir": str(export_dir),
        "cycle_snapshot": snap.model_dump(),
        "next_proposal_id": next_proposal_id,
        "cycle_usage": cycle_usage.model_dump(),
    }
