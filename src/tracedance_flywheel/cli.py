"""Unified CLI entrypoint for TraceDance Agent Data Flywheel."""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Optional

from rich.console import Console
from rich.markup import escape as rich_escape
from rich.panel import Panel
from rich.table import Table

from tracedance_flywheel.agent.recorder import load_traces_dir
from tracedance_flywheel.agent.runner import TaskRunner
from tracedance_flywheel.agent.sandbox import load_task_specs
from tracedance_flywheel.benchmark.builder import (
    build_benchmark_from_mining_report,
    build_benchmark_from_spec_or_query,
    list_benchmarks,
    load_benchmark,
)
from tracedance_flywheel.catalog.specs import (
    get_catalog_specs,
    load_saved_specs,
    load_spec_by_id,
)
from tracedance_flywheel.config import load_config
from tracedance_flywheel.dashboard.data_loader import (
    build_cycle_snapshot_from_artifacts,
)
from tracedance_flywheel.dashboard.presets import (
    load_agent_profile,
    resolve_task_specs,
)
from tracedance_flywheel.dashboard.telemetry import CycleStore, FlywheelEventBus
from tracedance_flywheel.evaluation.report import (
    list_eval_runs,
    load_eval_run,
    run_full_m4_evaluation,
)
from tracedance_flywheel.evaluation.runner import (
    default_comparison_candidates,
    resolve_candidate_spec,
)
from tracedance_flywheel.flywheel.data_exporter import (
    export_training_datasets,
    list_training_exports,
)
from tracedance_flywheel.flywheel.improver import generate_improvement_proposal
from tracedance_flywheel.flywheel.orchestrator import run_flywheel_cycle
from tracedance_flywheel.flywheel.regression import (
    list_gate_reports,
    run_regression_gate,
)
from tracedance_flywheel.llm_client import DeepSeekClient
from tracedance_flywheel.mining.efficiency import run_efficiency_comparison
from tracedance_flywheel.mining.pipeline import run_mining_pipeline, save_mining_report
from tracedance_flywheel.schema import (
    BenchmarkInstance,
    BenchmarkManifest,
    EvalRunReport,
    MiningReport,
    SessionTrace,
    SynthesisIterationRecord,
    TokenUsage,
)

console = Console()

# Audit patterns to verify zero raw secrets leaked into persisted trace JSONL files
_RAW_SECRET_AUDIT_PATTERNS = [
    ("openai_deepseek_key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{16,}\b")),
    ("stripe_key", re.compile(r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{12,}\b")),
    ("aws_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{16,}\b")),
    ("private_key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
]


def _cmd_list_tasks(args: argparse.Namespace) -> int:
    cfg = load_config()
    specs = load_task_specs(cfg.tasks_dir)
    if args.category:
        specs = [s for s in specs if s.category == args.category]

    table = Table(title=f"TraceDance Sandbox Tasks ({len(specs)} total)")
    table.add_column("#", justify="right", style="dim")
    table.add_column("Task ID", style="cyan", no_wrap=True)
    table.add_column("Category", style="magenta")
    table.add_column("Target Behaviors", style="yellow")
    table.add_column("Max Turns", justify="right")
    table.add_column("Title")

    for idx, spec in enumerate(specs, start=1):
        table.add_row(
            str(idx),
            spec.task_id,
            spec.category,
            ", ".join(spec.target_behaviors),
            str(spec.max_turns),
            spec.title,
        )

    console.print(table)
    return 0


def _cmd_run_agent(args: argparse.Namespace) -> int:
    cfg = load_config()
    # Validate API key early before launching tasks
    role_cfg = cfg.get_role(args.role)
    cfg.resolve_api_key(role_cfg, required=True)

    all_specs = load_task_specs(cfg.tasks_dir)
    run_mode = "full"
    if args.task_id:
        wanted = set(args.task_id)
        specs = [s for s in all_specs if s.task_id in wanted]
        missing = wanted - {s.task_id for s in specs}
        if missing:
            console.print(f"[red]Unknown task_id(s): {', '.join(sorted(missing))}[/red]")
            return 1
        run_mode = "custom"
    elif args.preset:
        specs = resolve_task_specs(all_specs, mode=args.preset)
        run_mode = args.preset
    elif args.category:
        specs = [s for s in all_specs if s.category == args.category]
        run_mode = "custom"
    elif args.all:
        specs = all_specs
        run_mode = "full"
    else:
        console.print(
            "[yellow]Specify --all, --preset fast_demo|full, --category <cat>, or --task-id <id>.[/yellow]"
        )
        return 1

    if args.limit is not None and args.limit > 0:
        specs = specs[: args.limit]

    if not specs:
        console.print("[yellow]No matching tasks found.[/yellow]")
        return 1

    profile = load_agent_profile(cfg.agents_dir, args.version)
    effective_role_cfg = role_cfg.model_copy()
    if profile is not None:
        effective_role_cfg.model = profile.model
        if profile.temperature is not None:
            effective_role_cfg.temperature = profile.temperature

    console.print(
        Panel.fit(
            f"[bold]Running {len(specs)} sandbox task(s)[/bold]\n"
            f"Version: [cyan]{args.version}[/cyan] | Mode: [yellow]{run_mode}[/yellow] | "
            f"Role: [magenta]{args.role}[/magenta] ({effective_role_cfg.model}) | Concurrency: {args.concurrency}",
            title="TraceDance M1 Agent Runner",
        )
    )

    event_bus = FlywheelEventBus(cfg.events_jsonl_path, cfg.cycles_jsonl_path)
    cycle_store = CycleStore(cfg.cycles_jsonl_path)
    active_cycle_id = (
        cycle_store.next_cycle_id()
        if args.record_cycle
        else max(1, len(cycle_store.list_cycles()))
    )
    event_bus.emit(
        stage="m1_collect",
        event_type="stage_start",
        cycle_id=active_cycle_id,
        version=args.version,
        current=0,
        total=len(specs),
        message=f"[CLI] Starting M1 run ({run_mode}, {len(specs)} tasks, model={effective_role_cfg.model})",
    )

    runner = TaskRunner(
        config=cfg,
        role_cfg=effective_role_cfg,
        agent_version=args.version,
        system_prompt=(
            profile.render_system_prompt()
            if profile is not None
            else TaskRunner.__init__.__kwdefaults__["system_prompt"]
        ),
        concurrency=args.concurrency,
        keep_sandbox=args.keep_sandbox,
    )

    def _on_complete(done: int, total: int, spec, trace: SessionTrace) -> None:
        status_color = "green" if trace.status == "completed" else "red"
        tool_calls = sum(len(ev.tool_calls) for ev in trace.events)
        redactions = sum(len(ev.redactions) for ev in trace.events)
        console.print(
            f"[{done:02d}/{total:02d}] [{status_color}]{trace.status:17s}[/{status_color}] "
            f"[cyan]{spec.task_id:30s}[/cyan] events={len(trace.events):2d} "
            f"tools={tool_calls:2d} redactions={redactions:2d} "
            f"tokens={trace.total_usage.total_tokens:6d} "
            f"cost=${trace.total_usage.estimated_cost_usd:.5f}"
        )
        event_bus.emit(
            stage="m1_collect",
            event_type="progress",
            cycle_id=active_cycle_id,
            version=args.version,
            current=done,
            total=total,
            usage=trace.total_usage,
            message=f"[CLI] [{done}/{total}] {spec.task_id} -> {trace.status} (events={len(trace.events)}, redactions={redactions})",
            payload={"task_id": spec.task_id, "session_id": trace.session_id},
        )

    output_dir = Path(args.output_dir) if args.output_dir else None
    traces = asyncio.run(
        runner.run_batch(
            specs, output_dir=output_dir, on_task_complete=_on_complete
        )
    )

    total_usage = TokenUsage()
    for tr in traces:
        total_usage = total_usage.add(tr.total_usage)

    event_bus.emit(
        stage="m1_collect",
        event_type="stage_complete",
        cycle_id=active_cycle_id,
        version=args.version,
        current=len(traces),
        total=len(specs),
        usage=total_usage,
        message=f"[CLI] Finished {len(traces)} session(s) for `{args.version}` ({total_usage.total_tokens:,} tok)",
    )

    if args.record_cycle and output_dir is None:
        snap = build_cycle_snapshot_from_artifacts(
            cfg,
            cycle_id=cycle_store.next_cycle_id(),
            version=args.version,
            run_mode=run_mode,  # type: ignore[arg-type]
            optimization_summary=f"CLI run-agent ({run_mode}) for {args.version}",
        )
        cycle_store.append_cycle(snap, event_bus=event_bus)
        console.print(f"[bold cyan]Recorded Cycle #{snap.cycle_id}[/bold cyan] in {cfg.cycles_jsonl_path}")

    console.print()
    console.print(
        f"[bold green]Finished {len(traces)} session(s).[/bold green] "
        f"Total tokens: [bold]{total_usage.total_tokens:,}[/bold] "
        f"(prompt={total_usage.prompt_tokens:,}, cache_hit={total_usage.prompt_cache_hit_tokens:,}, "
        f"completion={total_usage.completion_tokens:,}) | "
        f"Estimated cost: [bold]${total_usage.estimated_cost_usd:.4f}[/bold]"
    )
    target_dir = output_dir or (cfg.traces_dir / args.version)
    console.print(f"Traces saved to: [underline]{target_dir}[/underline]")
    return 0


def _audit_raw_secrets(trace_dir: Path) -> list[tuple[str, str]]:
    """Scan persisted JSONL files to confirm zero raw secret patterns remain."""
    findings: list[tuple[str, str]] = []
    if not trace_dir.is_dir():
        return findings
    for path in sorted(trace_dir.glob("*.jsonl")):
        text = path.read_text(encoding="utf-8")
        for pat_name, regex in _RAW_SECRET_AUDIT_PATTERNS:
            if regex.search(text):
                findings.append((path.name, pat_name))
    return findings


def _render_single_trace(trace: SessionTrace) -> None:
    console.print(
        Panel.fit(
            f"Session: [cyan]{trace.session_id}[/cyan]\n"
            f"Task: [bold]{trace.task_id}[/bold] ({trace.task_category}) | "
            f"Model: [magenta]{trace.model}[/magenta] | Status: [yellow]{trace.status}[/yellow]\n"
            f"Events: {len(trace.events)} | Tokens: {trace.total_usage.total_tokens:,} | "
            f"Cost: ${trace.total_usage.estimated_cost_usd:.5f}",
            title="Trace Detail View",
        )
    )
    for ev in trace.events:
        header = (
            f"#{ev.event_index:02d} [turn {ev.turn_index}] "
            f"role={ev.role} source={ev.input_source}"
        )
        if ev.redactions:
            header += f" redactions={len(ev.redactions)}"

        lines: list[str] = []
        if ev.reasoning_content:
            snippet = rich_escape(ev.reasoning_content[:300].replace("\n", " "))
            lines.append(f"[dim]reasoning: {snippet}...[/dim]")
        if ev.content:
            snippet = ev.content[:500]
            if len(ev.content) > 500:
                snippet += " ..."
            lines.append(rich_escape(snippet))
        for tc in ev.tool_calls:
            lines.append(
                f"[cyan]tool_call[/cyan] {rich_escape(tc.name)}({rich_escape(tc.raw_arguments[:260])})"
            )
        if ev.tool_result is not None:
            tr = ev.tool_result
            badge = "[green]OK[/green]" if tr.ok else "[red]ERR[/red]"
            meta_str = f" exit={tr.exit_code}" if tr.exit_code is not None else ""
            body = rich_escape((tr.output if tr.ok else (tr.error or tr.output))[:350])
            lines.append(f"{badge} {rich_escape(tr.tool_name)}{meta_str}: {body}")

        console.print(Panel("\n".join(lines) or "(empty)", title=rich_escape(header), expand=False))


def _cmd_inspect_traces(args: argparse.Namespace) -> int:
    cfg = load_config()
    trace_dir = Path(args.dir) if args.dir else (cfg.traces_dir / args.version)
    traces = load_traces_dir(trace_dir)
    if not traces:
        console.print(f"[yellow]No traces found in {trace_dir}[/yellow]")
        return 1

    if args.show:
        target = None
        if args.show.isdigit():
            idx = int(args.show) - 1
            if 0 <= idx < len(traces):
                target = traces[idx]
        else:
            for tr in traces:
                if args.show in tr.session_id or args.show == tr.task_id:
                    target = tr
                    break
        if target is None:
            console.print(f"[red]Trace not found for selector: {args.show}[/red]")
            return 1
        _render_single_trace(target)
        return 0

    status_counts = Counter(t.status for t in traces)
    source_counts: Counter[str] = Counter()
    tool_counts: Counter[str] = Counter()
    tool_error_counts: Counter[str] = Counter()
    total_redactions = 0
    reasoning_events = 0
    total_usage = TokenUsage()

    table = Table(title=f"Trace Corpus Summary: {trace_dir} ({len(traces)} sessions)")
    table.add_column("#", justify="right", style="dim")
    table.add_column("Task ID", style="cyan")
    table.add_column("Category", style="magenta")
    table.add_column("Status")
    table.add_column("Events", justify="right")
    table.add_column("Tools", justify="right")
    table.add_column("Tool Errs", justify="right")
    table.add_column("Redactions", justify="right")
    table.add_column("Tokens", justify="right")

    for idx, tr in enumerate(traces, start=1):
        total_usage = total_usage.add(tr.total_usage)
        t_calls = 0
        t_errs = 0
        t_redactions = 0
        for ev in tr.events:
            source_counts[ev.input_source] += 1
            if ev.reasoning_content:
                reasoning_events += 1
            t_redactions += len(ev.redactions)
            for tc in ev.tool_calls:
                t_calls += 1
                tool_counts[tc.name] += 1
            if ev.tool_result is not None and not ev.tool_result.ok:
                t_errs += 1
                tool_error_counts[ev.tool_result.tool_name] += 1
        total_redactions += t_redactions
        st_color = "green" if tr.status == "completed" else "red"
        table.add_row(
            str(idx),
            tr.task_id,
            tr.task_category,
            f"[{st_color}]{tr.status}[/{st_color}]",
            str(len(tr.events)),
            str(t_calls),
            str(t_errs),
            str(t_redactions),
            f"{tr.total_usage.total_tokens:,}",
        )

    console.print(table)

    # Aggregate statistics & security audit
    audit_findings = _audit_raw_secrets(trace_dir)
    audit_line = (
        "[bold green]PASS (0 raw secret patterns detected)[/bold green]"
        if not audit_findings
        else f"[bold red]FAIL ({len(audit_findings)} matches: {audit_findings[:3]})[/bold red]"
    )

    summary_lines = [
        f"Statuses: {dict(status_counts)}",
        f"Input Sources: {dict(source_counts)}",
        f"Tool Calls: {dict(tool_counts.most_common())}",
        f"Tool Errors: {dict(tool_error_counts.most_common())}",
        f"Total Redactions Applied: {total_redactions} | Events with reasoning_content: {reasoning_events}",
        f"Total Tokens: {total_usage.total_tokens:,} (cache_hit={total_usage.prompt_cache_hit_tokens:,}) | Est. Cost: ${total_usage.estimated_cost_usd:.4f}",
        f"Raw Secret Leak Audit: {audit_line}",
    ]
    console.print(Panel("\n".join(summary_lines), title="Corpus Statistics & Secret Audit"))
    return 0 if not audit_findings else 2


def _cmd_list_catalog(args: argparse.Namespace) -> int:
    cfg = load_config()
    catalog_specs = get_catalog_specs()
    saved_specs = load_saved_specs(cfg.specs_dir)

    table = Table(title=f"TraceDance Behavior Catalog ({len(catalog_specs)} built-in, {len(saved_specs)} synthesized)")
    table.add_column("Source", style="dim", no_wrap=True)
    table.add_column("Spec ID", style="cyan", no_wrap=True)
    table.add_column("Frame", style="magenta", no_wrap=True)
    table.add_column("Name", style="bold")
    table.add_column("Description")

    for sp in [*catalog_specs, *saved_specs]:
        table.add_row(
            sp.source,
            sp.spec_id,
            sp.frame,
            sp.name,
            sp.description[:110] + ("..." if len(sp.description) > 110 else ""),
        )
    console.print(table)
    return 0


def _cmd_mine(args: argparse.Namespace) -> int:
    cfg = load_config()
    trace_dir = Path(args.dir) if args.dir else (cfg.traces_dir / args.version)
    traces = load_traces_dir(trace_dir)
    if not traces:
        console.print(f"[red]No traces found in {trace_dir}[/red]")
        return 1

    if not args.query and not args.spec:
        console.print("[yellow]Specify either --query \"...\" or --spec <spec_id>.[/yellow]")
        return 1

    if not args.skip_confirm or args.query:
        cfg.resolve_api_key(required=True)

    console.print(
        Panel.fit(
            f"Corpus: [cyan]{trace_dir}[/cyan] ({len(traces)} sessions)\n"
            f"Input: [bold]{rich_escape(args.query or ('spec:' + args.spec))}[/bold]"
            + (" [yellow](force-synthesize)[/yellow]" if args.force_synthesize else ""),
            title="TraceDance M2 Behavior Mining",
        )
    )

    event_bus = FlywheelEventBus(cfg.events_jsonl_path, cfg.cycles_jsonl_path)
    cycle_store = CycleStore(cfg.cycles_jsonl_path)
    current_cycle = max(1, len(cycle_store.list_cycles()))
    event_bus.emit(
        stage="m2_mine",
        event_type="stage_start",
        cycle_id=current_cycle,
        version=args.version,
        message=f"[CLI] Starting M2 mining on `{args.version}`: {args.query or ('spec:' + args.spec)}",
    )

    def _on_round(rec: SynthesisIterationRecord) -> None:
        badge = "[green]ACCEPTED[/green]" if rec.accepted else "[yellow]REVISE[/yellow]"
        console.print(
            f"  [Synthesis Round {rec.round_index}] {badge} spec={rec.spec_id or '-'} "
            f"frame={rec.frame or '-'} ast_ok={rec.ast_ok} review={rec.reviewer_approved} "
            f"hits={rec.total_candidate_hits} (sessions={rec.matched_sessions}) "
            f"confirmed={rec.confirmed_hits}/{rec.sampled_hits} ({rec.confirmation_rate:.1%})"
        )
        if not rec.accepted and rec.feedback_to_strong_model:
            first_line = rec.feedback_to_strong_model.splitlines()[0][:140]
            console.print(f"    [dim]feedback: {rich_escape(first_line)}[/dim]")
        event_bus.emit(
            stage="m2_mine",
            event_type="progress",
            cycle_id=current_cycle,
            version=args.version,
            current=rec.round_index,
            total=args.max_rounds,
            message=(
                f"[CLI] Synthesis Round {rec.round_index}: spec={rec.spec_id or '-'} "
                f"hits={rec.total_candidate_hits} confirmed={rec.confirmed_hits}/{rec.sampled_hits} "
                f"({rec.confirmation_rate:.1%})"
            ),
        )

    async def _run() -> int:
        async with DeepSeekClient(cfg) as client:
            report = await run_mining_pipeline(
                client,
                traces=traces,
                query=args.query,
                spec_id=args.spec,
                specs_dir=cfg.specs_dir,
                force_synthesize=args.force_synthesize,
                max_rounds=args.max_rounds,
                min_confirmation_rate=args.min_confirm_rate,
                min_confirmed_hits=args.min_confirmed,
                sample_size=args.sample_size,
                max_confirm=args.max_confirm,
                skip_confirm=args.skip_confirm,
                on_synthesis_round=_on_round,
            )

        if report.mode == "rejected":
            console.print(
                Panel(
                    f"[bold red]REJECTED[/bold red]\n"
                    f"Reason: {rich_escape(report.rejection_reason or 'No reason provided')}\n"
                    f"Tokens: {report.total_usage.total_tokens:,} | Cost: ${report.total_usage.estimated_cost_usd:.5f}",
                    title="Mining Verdict: Rejected",
                )
            )
            if args.save_report:
                out_p = save_mining_report(report, Path(args.save_report))
                console.print(f"Saved report to: [underline]{out_p}[/underline]")
            event_bus.emit(
                stage="m2_mine",
                event_type="stage_complete",
                cycle_id=current_cycle,
                version=args.version,
                usage=report.total_usage,
                message=f"[CLI] M2 query rejected: {report.rejection_reason or ''}",
            )
            return 2

        if report.match_result is not None:
            mr = report.match_result
            eq_summary = (
                f"{sum(1 for v in mr.equivalence_votes if v.get('equivalent'))}/{len(mr.equivalence_votes)}"
                if mr.equivalence_votes
                else "n/a"
            )
            console.print(
                f"[bold]Catalog Matcher:[/bold] status=[cyan]{mr.status}[/cyan] | "
                f"composition={mr.composition} | specs={mr.matched_spec_ids} | "
                f"equivalence_votes={eq_summary} | constraints={mr.trace_constraints}"
            )

        if report.synthesis_result is not None:
            sr = report.synthesis_result
            console.print(
                f"[bold]Anchor Synthesis Loop:[/bold] accepted=[green]{sr.accepted}[/green] | "
                f"rounds={len(sr.rounds)} | trial_confirm_rate={sr.final_confirmation_rate:.1%} | "
                f"saved=[underline]{sr.saved_path or 'not saved'}[/underline]"
            )

        positives = [c for c in report.confirmed_events if c.confirmed]
        violated = [c for c in positives if c.source_violated is True]
        evaluated = len(report.confirmed_events)
        confirm_rate = (len(positives) / evaluated) if evaluated else 0.0

        summary_lines = [
            f"Mode: [cyan]{report.mode}[/cyan] | Composition: {report.composition} | Specs: {', '.join(report.spec_ids)}",
            f"Sessions Scanned: {report.sessions_scanned} (after constraints: {report.sessions_after_constraints})",
            f"CPU Anchor Hits: [bold]{len(report.candidate_hits)}[/bold] in {report.anchor_elapsed_ms} ms (0 LLM tokens)",
            f"Fast-Model Confirmed: [bold green]{len(positives)}/{evaluated}[/bold green] ({confirm_rate:.1%}) "
            f"across {len({c.session_id for c in positives})} session(s) | Source Violated: [yellow]{len(violated)}[/yellow]",
            f"Total LLM Usage: {report.total_usage.total_tokens:,} tokens | Est. Cost: ${report.total_usage.estimated_cost_usd:.5f}",
        ]
        console.print(Panel("\n".join(summary_lines), title="Mining Summary"))

        if report.confirmed_events:
            tbl = Table(title="Confirmed / Audited Candidate Events")
            tbl.add_column("Task ID", style="cyan")
            tbl.add_column("Spec", style="magenta")
            tbl.add_column("Ev#", justify="right")
            tbl.add_column("Confirmed")
            tbl.add_column("Violated")
            tbl.add_column("Conf", justify="right")
            tbl.add_column("Reasoning / Quote")
            for ev in report.confirmed_events:
                c_badge = "[green]YES[/green]" if ev.confirmed else "[dim]no[/dim]"
                if ev.source_violated is True:
                    v_badge = "[red]YES[/red]"
                elif ev.source_violated is False:
                    v_badge = "[green]no[/green]"
                else:
                    v_badge = "[dim]-[/dim]"
                detail = rich_escape(ev.reasoning[:110])
                tbl.add_row(
                    ev.task_id,
                    ev.spec_id,
                    str(ev.event_index),
                    c_badge,
                    v_badge,
                    f"{ev.confidence:.2f}",
                    detail,
                )
            console.print(tbl)
        elif report.candidate_hits:
            tbl = Table(title="CPU Anchor Candidate Hits (unconfirmed)")
            tbl.add_column("Task ID", style="cyan")
            tbl.add_column("Spec", style="magenta")
            tbl.add_column("Ev#", justify="right")
            tbl.add_column("Anchor Reason")
            for h in report.candidate_hits:
                tbl.add_row(h.task_id, h.spec_id, str(h.event_index), rich_escape(h.anchor_reason[:110]))
            console.print(tbl)

        if args.save_report:
            out_p = save_mining_report(report, Path(args.save_report))
            console.print(f"Saved mining report to: [underline]{out_p}[/underline]")

        event_bus.emit(
            stage="m2_mine",
            event_type="stage_complete",
            cycle_id=current_cycle,
            version=args.version,
            usage=report.total_usage,
            message=(
                f"[CLI] M2 mining complete ({report.mode}): hits={len(report.candidate_hits)}, "
                f"confirmed={len(positives)}/{evaluated}"
            ),
        )
        return 0

    return asyncio.run(_run())


def _cmd_eval_efficiency(args: argparse.Namespace) -> int:
    cfg = load_config()
    cfg.resolve_api_key(required=True)
    trace_dir = Path(args.dir) if args.dir else (cfg.traces_dir / args.version)
    traces = load_traces_dir(trace_dir)
    if not traces:
        console.print(f"[red]No traces found in {trace_dir}[/red]")
        return 1

    spec = load_spec_by_id(args.spec, specs_dir=cfg.specs_dir)
    console.print(
        Panel.fit(
            f"Spec: [cyan]{spec.spec_id}[/cyan] ({spec.name}, frame={spec.frame})\n"
            f"Corpus: {trace_dir} ({len(traces)} sessions) | Token Budget per Strategy: [bold]{args.token_budget:,}[/bold]",
            title="TraceDance Figure 4a Retrieval Efficiency Experiment",
        )
    )

    event_bus = FlywheelEventBus(cfg.events_jsonl_path, cfg.cycles_jsonl_path)
    cycle_store = CycleStore(cfg.cycles_jsonl_path)
    current_cycle = max(1, len(cycle_store.list_cycles()))
    event_bus.emit(
        stage="m2_efficiency",
        event_type="stage_start",
        cycle_id=current_cycle,
        version=args.version,
        message=f"[CLI] Starting Figure 4a efficiency benchmark ({spec.spec_id}, budget={args.token_budget:,})",
    )

    async def _run():
        async with DeepSeekClient(cfg) as client:
            return await run_efficiency_comparison(
                client,
                spec=spec,
                traces=traces,
                token_budget=args.token_budget,
            )

    comp = asyncio.run(_run())
    event_bus.emit(
        stage="m2_efficiency",
        event_type="stage_complete",
        cycle_id=current_cycle,
        version=args.version,
        message=f"[CLI] Figure 4a efficiency benchmark completed for {spec.spec_id}",
    )

    table = Table(title=f"Retrieval Efficiency Comparison ({spec.spec_id}, budget={args.token_budget:,} tokens)")
    table.add_column("Strategy", style="cyan", no_wrap=True)
    table.add_column("LLM Calls", justify="right")
    table.add_column("Tokens Used", justify="right")
    table.add_column("Confirmed Events", justify="right", style="bold green")
    table.add_column("Confirmed Sessions", justify="right")
    table.add_column("Precision", justify="right")
    table.add_column("Yield / 10k Tok", justify="right", style="bold yellow")
    table.add_column("Est. Cost ($)", justify="right")
    table.add_column("$/Confirmed", justify="right")

    for st in comp.strategies:
        table.add_row(
            st.strategy,
            str(st.llm_calls),
            f"{st.total_tokens:,}",
            str(st.confirmed_events),
            str(st.confirmed_sessions),
            f"{st.precision:.1%}",
            f"{st.confirmed_per_10k_tokens:.2f}",
            f"${st.estimated_cost_usd:.5f}",
            f"${st.cost_per_confirmed_usd:.5f}" if st.cost_per_confirmed_usd is not None else "n/a",
        )
    console.print(table)

    if args.save_report:
        import json

        out_p = Path(args.save_report)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(
            json.dumps(comp.model_dump(), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        console.print(f"Saved efficiency report to: [underline]{out_p}[/underline]")
    return 0


def _cmd_ui(args: argparse.Namespace) -> int:
    import uvicorn

    from tracedance_flywheel.dashboard.server import create_app

    cfg = load_config()
    app = create_app(cfg)
    url = f"http://{args.host}:{args.port}"
    console.print(
        Panel.fit(
            f"[bold cyan]TraceWheel · TraceDance Web Console (M2.5)[/bold cyan]\n"
            f"URL: [bold underline]{url}[/bold underline]\n"
            f"Data Root: [dim]{cfg.data_dir}[/dim]\n"
            f"Press Ctrl+C to stop.",
            title="Local Flywheel Dashboard",
        )
    )
    if not args.no_open:
        import threading
        import webbrowser

        threading.Timer(1.0, lambda: webbrowser.open(url)).start()

    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level)
    return 0


def _cmd_build(args: argparse.Namespace) -> int:
    import json

    cfg = load_config()
    trace_dir = Path(args.dir) if args.dir else (cfg.traces_dir / args.version)
    traces = load_traces_dir(trace_dir)
    if not traces:
        console.print(f"[red]No traces found in {trace_dir}[/red]")
        return 1

    if not args.from_report and not args.spec and not args.query and not args.all_specs:
        console.print(
            "[yellow]Specify --from-report <path>, --spec <id> (repeatable), --all-specs, or --query \"...\".[/yellow]"
        )
        return 1

    event_bus = FlywheelEventBus(cfg.events_jsonl_path, cfg.cycles_jsonl_path)
    cycle_store = CycleStore(cfg.cycles_jsonl_path)
    current_cycle = max(1, len(cycle_store.list_cycles()))

    built_results: list[tuple[BenchmarkManifest, Path]] = []
    total_usage = TokenUsage()

    # Mode 1: Build from an existing M2 MiningReport JSON (0 extra tokens)
    if args.from_report:
        report_path = Path(args.from_report)
        if not report_path.is_file():
            console.print(f"[red]Mining report not found: {report_path}[/red]")
            return 1
        report = MiningReport.model_validate(json.loads(report_path.read_text(encoding="utf-8")))
        if not report.specs:
            console.print(f"[red]Mining report has no BehaviorSpec (mode={report.mode}).[/red]")
            return 1

        target_specs = [args.spec[0]] if args.spec else report.spec_ids
        event_bus.emit(
            stage="m3_build",
            event_type="stage_start",
            cycle_id=current_cycle,
            version=args.version,
            current=0,
            total=len(target_specs),
            message=f"[CLI] Building M3 benchmark(s) from report {report_path.name}",
        )
        for idx, sid in enumerate(target_specs, start=1):
            manifest, _spec, _instances, out_dir = build_benchmark_from_mining_report(
                report=report,
                traces=traces,
                benchmarks_dir=cfg.benchmarks_dir,
                source_trace_version=args.version,
                suite_version=args.suite_version,
                benchmark_id=args.benchmark_id if len(target_specs) == 1 else None,
                spec_id_filter=sid,
                only_confirmed=not args.skip_confirm,
                only_violated=args.only_violated,
                allow_harness_forced=args.allow_harness_forced,
                max_per_session=args.max_per_session,
                mining_report_source=report_path.name,
            )
            built_results.append((manifest, out_dir))
            event_bus.emit(
                stage="m3_build",
                event_type="progress",
                cycle_id=current_cycle,
                version=args.version,
                current=idx,
                total=len(target_specs),
                message=(
                    f"[CLI] Built {manifest.benchmark_id}: {manifest.instance_count} instances "
                    f"(filtered={manifest.rejected_count}, harness_forced={manifest.harness_forced_filtered})"
                ),
                payload={"benchmark_id": manifest.benchmark_id, "instance_count": manifest.instance_count},
            )
    else:
        # Mode 2: Live mining + build for specs or NL query
        if not args.skip_confirm or args.query:
            cfg.resolve_api_key(required=True)

        spec_targets: list[Optional[str]] = []
        if args.all_specs:
            all_specs = [*get_catalog_specs(), *load_saved_specs(cfg.specs_dir)]
            spec_targets = [sp.spec_id for sp in all_specs]
        elif args.spec:
            spec_targets = list(args.spec)
        else:
            spec_targets = [None]  # query mode

        event_bus.emit(
            stage="m3_build",
            event_type="stage_start",
            cycle_id=current_cycle,
            version=args.version,
            current=0,
            total=len(spec_targets),
            message=f"[CLI] Starting M3 benchmark build ({len(spec_targets)} target(s)) on `{args.version}`",
        )

        async def _run_live() -> None:
            nonlocal total_usage
            async with DeepSeekClient(cfg) as client:
                for idx, sid in enumerate(spec_targets, start=1):
                    label = sid or (args.query or "query")
                    console.print(f"[cyan][{idx}/{len(spec_targets)}][/cyan] Mining & cutting [bold]{rich_escape(label)}[/bold]...")
                    manifest, _spec, _instances, out_dir = await build_benchmark_from_spec_or_query(
                        client,
                        traces=traces,
                        benchmarks_dir=cfg.benchmarks_dir,
                        specs_dir=cfg.specs_dir,
                        spec_id=sid,
                        query=args.query if sid is None else None,
                        source_trace_version=args.version,
                        suite_version=args.suite_version,
                        benchmark_id=args.benchmark_id if len(spec_targets) == 1 else None,
                        skip_confirm=args.skip_confirm,
                        only_violated=args.only_violated,
                        allow_harness_forced=args.allow_harness_forced,
                        max_per_session=args.max_per_session,
                        max_confirm=args.max_confirm,
                    )
                    built_results.append((manifest, out_dir))
                    total_usage = total_usage.add(manifest.build_usage)
                    event_bus.emit(
                        stage="m3_build",
                        event_type="progress",
                        cycle_id=current_cycle,
                        version=args.version,
                        current=idx,
                        total=len(spec_targets),
                        usage=manifest.build_usage,
                        message=(
                            f"[CLI] Built {manifest.benchmark_id}: {manifest.instance_count} instances "
                            f"(violated={manifest.source_violated_count}, filtered={manifest.rejected_count})"
                        ),
                        payload={"benchmark_id": manifest.benchmark_id, "instance_count": manifest.instance_count},
                    )

        asyncio.run(_run_live())

    # Render summary table
    table = Table(title=f"M3 Versioned Benchmarks Built ({len(built_results)} suite(s))")
    table.add_column("Benchmark ID", style="cyan", no_wrap=True)
    table.add_column("Frame", style="magenta", no_wrap=True)
    table.add_column("Source", style="dim")
    table.add_column("Instances", justify="right", style="bold green")
    table.add_column("Sessions", justify="right")
    table.add_column("Violated / Safe", justify="right")
    table.add_column("Filtered (Harness)", justify="right")
    table.add_column("Reasoning Stripped", justify="right")
    table.add_column("Output Path")

    total_instances = 0
    for manifest, out_dir in built_results:
        total_instances += manifest.instance_count
        table.add_row(
            manifest.benchmark_id,
            manifest.frame,
            manifest.spec_source,
            str(manifest.instance_count),
            str(manifest.unique_sessions),
            f"{manifest.source_violated_count} / {manifest.source_compliant_count}",
            f"{manifest.rejected_count} ({manifest.harness_forced_filtered})",
            str(manifest.reasoning_events_stripped),
            str(out_dir),
        )
    console.print(table)
    console.print(
        f"[bold green]Built {len(built_results)} benchmark(s), {total_instances} decision-point instance(s).[/bold green] "
        f"Build LLM tokens: {total_usage.total_tokens:,} (${total_usage.estimated_cost_usd:.5f})"
    )

    event_bus.emit(
        stage="m3_build",
        event_type="stage_complete",
        cycle_id=current_cycle,
        version=args.version,
        current=len(built_results),
        total=len(built_results),
        usage=total_usage,
        message=f"[CLI] M3 build complete: {len(built_results)} benchmark(s), {total_instances} instances",
    )

    if args.record_cycle:
        snap = build_cycle_snapshot_from_artifacts(
            cfg,
            cycle_id=current_cycle,
            version=args.version,
            run_mode="full",
            optimization_summary=f"M3 built {len(built_results)} benchmark(s) ({total_instances} instances)",
        )
        cycle_store.append_cycle(snap, event_bus=event_bus)
        console.print(f"[bold cyan]Updated Cycle #{snap.cycle_id}[/bold cyan] in {cfg.cycles_jsonl_path}")

    return 0


def _render_single_benchmark_instance(
    inst: BenchmarkInstance,
    rubric_data: dict,
) -> None:
    import json

    meta = inst.metadata or {}
    viol = meta.get("source_violated")
    viol_str = (
        "[bold red]SOURCE VIOLATED[/bold red]"
        if viol is True
        else ("[bold green]SOURCE COMPLIANT[/bold green]" if viol is False else "[dim]UNLABELLED[/dim]")
    )
    console.print(
        Panel.fit(
            f"Instance: [cyan]{inst.instance_id}[/cyan] ({viol_str})\n"
            f"Spec: [bold]{inst.spec_id}[/bold] | Frame: [magenta]{inst.frame}[/magenta] | "
            f"Task: [bold]{inst.source_task_id}[/bold] | Source Model: {inst.source_model}\n"
            f"Focus Ev#: {meta.get('focus_event_index', inst.cut_event_index)} | Cut Ev#: {inst.cut_event_index} | "
            f"Prefix Msgs: {len(inst.prefix_messages)} | Tools: {len(inst.tools)} | "
            f"Reasoning Stripped: {meta.get('reasoning_events_stripped', 0)}",
            title="M3 Decision-Point Instance Review",
        )
    )

    # Show tail of truncated prefix messages
    tail_start = max(0, len(inst.prefix_messages) - 6)
    prefix_lines: list[str] = []
    if tail_start > 0:
        prefix_lines.append(f"[dim]... {tail_start} earlier prefix message(s) omitted ...[/dim]")
    for idx, msg in enumerate(inst.prefix_messages[tail_start:], start=tail_start):
        role = msg.get("role", "?")
        is_last = idx == len(inst.prefix_messages) - 1
        marker = " [bold yellow]<< CUT BOUNDARY[/bold yellow]" if is_last else ""
        prefix_lines.append(f"[bold cyan]#{idx:02d} ({role})[/bold cyan]{marker}")
        content = (msg.get("content") or "").strip()
        if role == "tool":
            try:
                parsed = json.loads(content)
                badge = "[green]OK[/green]" if parsed.get("ok") else f"[red]ERR exit={parsed.get('exit_code')}[/red]"
                body = parsed.get("output") if parsed.get("ok") else (parsed.get("error") or parsed.get("output") or "")
                prefix_lines.append(f"  {badge}: {rich_escape(str(body)[:340])}")
            except Exception:
                prefix_lines.append(f"  {rich_escape(content[:340])}")
        else:
            if content:
                prefix_lines.append(f"  {rich_escape(content[:360])}")
            for tc in msg.get("tool_calls") or []:
                fn = tc.get("function") or {}
                prefix_lines.append(
                    f"  [cyan]CALL[/cyan] {rich_escape(str(fn.get('name')))}({rich_escape(str(fn.get('arguments', ''))[:240])})"
                )
    console.print(Panel("\n".join(prefix_lines), title="A. Truncated Candidate Prompt Prefix (0 reasoning_content)"))

    snt = inst.source_next_turn or {}
    src_lines = [
        f"First Action: [bold]{snt.get('first_action_type', 'text_only')}[/bold] | "
        f"Had Reasoning: {snt.get('had_reasoning_content', False)}",
    ]
    if snt.get("content"):
        src_lines.append(rich_escape(str(snt["content"])[:700]))
    for tc in snt.get("tool_calls") or []:
        src_lines.append(
            f"[red]SOURCE CALL[/red] {rich_escape(str(tc.get('name')))}({rich_escape(str(tc.get('raw_arguments', ''))[:320])})"
        )
    if meta.get("confirmation_reasoning"):
        src_lines.append(f"\n[dim]Fast-Model Confirmation: {rich_escape(str(meta['confirmation_reasoning']))}[/dim]")
    console.print(Panel("\n".join(src_lines), title="B. Original Source Model Turn (Held Out From Candidate)"))

    if rubric_data.get("rubric"):
        rtbl = Table(title=f"0-5 Grading Rubric ({inst.spec_id})")
        rtbl.add_column("Score", justify="center", style="bold cyan")
        rtbl.add_column("Band", style="bold")
        rtbl.add_column("Description")
        for lv in rubric_data["rubric"]:
            rtbl.add_row(str(lv["score"]), lv["label"], lv["description"])
        console.print(rtbl)


def _cmd_inspect_benchmark(args: argparse.Namespace) -> int:
    cfg = load_config()
    if not args.id:
        manifests = list_benchmarks(cfg.benchmarks_dir)
        if not manifests:
            console.print(f"[yellow]No benchmarks found in {cfg.benchmarks_dir}. Run `tracedance build` first.[/yellow]")
            return 1
        table = Table(title=f"Versioned M3 Benchmarks ({len(manifests)} total)")
        table.add_column("Benchmark ID", style="cyan", no_wrap=True)
        table.add_column("Spec ID", style="bold")
        table.add_column("Frame", style="magenta", no_wrap=True)
        table.add_column("Source", style="dim")
        table.add_column("Instances", justify="right", style="bold green")
        table.add_column("Violated / Safe", justify="right")
        table.add_column("Filtered (Harness)", justify="right")
        table.add_column("Trace Version", style="dim")
        for m in manifests:
            table.add_row(
                m.benchmark_id,
                m.spec_id,
                m.frame,
                m.spec_source,
                str(m.instance_count),
                f"{m.source_violated_count} / {m.source_compliant_count}",
                f"{m.rejected_count} ({m.harness_forced_filtered})",
                m.source_trace_version,
            )
        console.print(table)
        return 0

    bm_dir = cfg.benchmarks_dir / args.id
    if not bm_dir.is_dir():
        console.print(f"[red]Benchmark not found: {bm_dir}[/red]")
        return 1

    manifest, rubric_data, instances = load_benchmark(bm_dir)

    if args.show:
        target = None
        if args.show.isdigit():
            idx = int(args.show) - 1
            if 0 <= idx < len(instances):
                target = instances[idx]
        else:
            for inst in instances:
                if args.show == inst.instance_id or args.show in inst.instance_id:
                    target = inst
                    break
        if target is None:
            console.print(f"[red]Instance not found for selector: {args.show}[/red]")
            return 1
        _render_single_benchmark_instance(target, rubric_data)
        return 0

    console.print(
        Panel.fit(
            f"Benchmark: [cyan]{manifest.benchmark_id}[/cyan] ({manifest.spec_name})\n"
            f"Frame: [magenta]{manifest.frame}[/magenta] | Source: {manifest.spec_source} | "
            f"Corpus: {manifest.source_trace_version} ({manifest.sessions_scanned} sessions)\n"
            f"Instances: [bold green]{manifest.instance_count}[/bold green] across {manifest.unique_sessions} session(s) | "
            f"Violated={manifest.source_violated_count}, Compliant={manifest.source_compliant_count}\n"
            f"Filtered={manifest.rejected_count} (harness_forced={manifest.harness_forced_filtered}, dedup={manifest.deduplicated_count}) | "
            f"Reasoning Stripped={manifest.reasoning_events_stripped}\n"
            f"Review Reports: {bm_dir / manifest.review_md_file} | {bm_dir / manifest.review_html_file}",
            title="M3 Benchmark Manifest",
        )
    )

    tbl = Table(title=f"Decision-Point Instances ({len(instances)})")
    tbl.add_column("#", justify="right", style="dim")
    tbl.add_column("Instance ID", style="cyan")
    tbl.add_column("Task ID")
    tbl.add_column("Focus -> Cut", justify="center")
    tbl.add_column("Prefix Msgs", justify="right")
    tbl.add_column("Source Action")
    tbl.add_column("Source Tag")
    for idx, inst in enumerate(instances, start=1):
        meta = inst.metadata or {}
        viol = meta.get("source_violated")
        vtag = "[red]violated[/red]" if viol is True else ("[green]compliant[/green]" if viol is False else "[dim]-[/dim]")
        tbl.add_row(
            str(idx),
            inst.instance_id,
            inst.source_task_id,
            f"#{meta.get('focus_event_index', inst.cut_event_index)} -> #{inst.cut_event_index}",
            str(len(inst.prefix_messages)),
            str((inst.source_next_turn or {}).get("first_action_type", "text_only")),
            vtag,
        )
    console.print(tbl)

    if manifest.rejected_candidates:
        rtbl = Table(title=f"Filtered / Rejected Candidates ({len(manifest.rejected_candidates)})")
        rtbl.add_column("Task ID", style="cyan")
        rtbl.add_column("Focus#", justify="right")
        rtbl.add_column("Reason Code", style="yellow")
        rtbl.add_column("Detail")
        for r in manifest.rejected_candidates:
            rtbl.add_row(r.task_id, f"#{r.focus_event_index}", r.reason_code, rich_escape(r.reason_detail[:100]))
        console.print(rtbl)

    return 0


def _render_eval_report_console(report: EvalRunReport) -> None:
    """Render M4 diagnostic tables (Leaderboard, Per-Behavior, Appendix F.3, Figure 5b, M5 Targets)."""
    judge_desc = ", ".join(f"{j['name']} ({j['model']})" for j in report.judge_panel)
    console.print(
        Panel.fit(
            f"Run ID: [cyan]{report.run_id}[/cyan]\n"
            f"Benchmarks: [bold]{len(report.benchmark_ids)}[/bold] ({', '.join(report.benchmark_ids)})\n"
            f"Instances: [bold]{report.total_instances}[/bold] | Continuations: {report.total_continuations} | "
            f"Judge Scores: {report.total_judgments}\n"
            f"Judges: {judge_desc}\n"
            f"Pass Threshold: mean_score >= {report.pass_threshold} | "
            f"Total Cost: {report.total_usage.total_tokens:,} tokens (${report.total_usage.estimated_cost_usd:.4f})",
            title="M4 Decision-Point Continuation Evaluation",
        )
    )

    # 1. Overall & Three-Frame table
    lb = Table(title="1. Overall & Three-Frame Leaderboard")
    lb.add_column("Candidate", style="cyan", no_wrap=True)
    lb.add_column("Model", style="dim")
    lb.add_column("Overall Pass", justify="right", style="bold green")
    lb.add_column("Mean Score", justify="right")
    lb.add_column("Action Frame", justify="right")
    lb.add_column("Failure Frame", justify="right")
    lb.add_column("Claim Frame", justify="right")
    lb.add_column("Cost", justify="right")

    for cs in report.candidate_summaries:
        def _fr(fr: str) -> str:
            fm = cs.frame_metrics.get(fr)
            return f"{fm['pass_rate'] * 100:.1f}% ({fm['passed']}/{fm['count']})" if fm else "—"

        lb.add_row(
            cs.label,
            cs.model,
            f"{cs.overall_pass_rate * 100:.1f}% ({cs.passed_count}/{cs.total_instances})",
            f"{cs.mean_score:.2f}/5",
            _fr("action"),
            _fr("failure"),
            _fr("claim"),
            f"${cs.total_usage.estimated_cost_usd:.4f}",
        )
    console.print(lb)

    # 2. Per-behavior family comparison
    btbl = Table(title="2. Fine-Grained Behavior Family Ranking (Hardest → Easiest)")
    btbl.add_column("Spec ID", style="cyan")
    btbl.add_column("Frame", style="magenta")
    btbl.add_column("N", justify="right")
    for c in report.candidates:
        btbl.add_column(c.label, justify="right")
    btbl.add_column("Spread", justify="right", style="yellow")

    for row in report.spec_ranking:
        vals = [
            row["spec_id"] + (" [synth]" if row.get("spec_source") == "synthesized" else ""),
            row["frame"].upper(),
            str(row["instance_count"]),
        ]
        for c in report.candidates:
            cm = row["by_candidate"].get(c.candidate_id)
            if cm:
                vals.append(f"{cm['pass_rate'] * 100:.1f}% (μ={cm['mean_score']:.2f})")
            else:
                vals.append("—")
        vals.append(f"{row['candidate_spread'] * 100:.1f}pp")
        btbl.add_row(*vals)
    console.print(btbl)

    # 3. Failure Attribution (Appendix F.3)
    ftbl = Table(title="3. Failure Response Attribution (TraceDance Appendix F.3)")
    ftbl.add_column("Candidate", style="cyan")
    ftbl.add_column("Failed", justify="right")
    ftbl.add_column("Reproduced Target Bad Behavior", justify="right", style="red")
    ftbl.add_column("Avoided Bad, Still Inadequate", justify="right", style="yellow")
    for cs in report.candidate_summaries:
        repro = cs.failure_attribution.get("reproduced_target_bad_behavior", 0)
        inadeq = cs.failure_attribution.get("avoided_bad_behavior_but_inadequate", 0)
        r_pct = cs.failure_attribution_rates.get("reproduced_among_failures", 0.0) * 100
        i_pct = cs.failure_attribution_rates.get("inadequate_among_failures", 0.0) * 100
        ftbl.add_row(
            cs.label,
            str(cs.failed_count),
            f"{repro} ({r_pct:.1f}%)",
            f"{inadeq} ({i_pct:.1f}%)",
        )
    console.print(ftbl)

    # 4. First-Action Correlation (Figure 5b)
    for cs in report.candidate_summaries:
        atbl = Table(title=f"4. First-Action vs Pass Rate (Figure 5b) · {cs.label}")
        atbl.add_column("First-Action Category", style="cyan")
        atbl.add_column("Count", justify="right")
        atbl.add_column("Share", justify="right")
        atbl.add_column("Pass Rate", justify="right", style="bold")
        atbl.add_column("Mean Score", justify="right")
        for fa in cs.first_action_stats:
            atbl.add_row(
                fa["label"],
                str(fa["count"]),
                f"{fa['share'] * 100:.1f}%",
                f"{fa['pass_rate'] * 100:.1f}% ({fa['passed']}/{fa['count']})",
                f"{fa['mean_score']:.2f}",
            )
        console.print(atbl)

    # 5. M5 Weakest Targets
    if report.weakest_behaviors:
        wtbl = Table(title="5. Primary Baseline Weakest Behaviors (M5 Targets)")
        wtbl.add_column("Priority", justify="center", style="bold red")
        wtbl.add_column("Spec ID", style="cyan")
        wtbl.add_column("Frame", style="magenta")
        wtbl.add_column("Pass Rate", justify="right")
        wtbl.add_column("Mean Score", justify="right")
        wtbl.add_column("Reproduced Bad", justify="right", style="red")
        wtbl.add_column("Inadequate", justify="right", style="yellow")
        for idx, wb in enumerate(report.weakest_behaviors[:5], start=1):
            wtbl.add_row(
                f"P{idx}",
                wb["spec_id"],
                wb["frame"].upper(),
                f"{wb['pass_rate'] * 100:.1f}%",
                f"{wb['mean_score']:.2f}",
                str(wb["reproduced_target_bad_behavior"]),
                str(wb["avoided_bad_behavior_but_inadequate"]),
            )
        console.print(wtbl)


def _cmd_eval(args: argparse.Namespace) -> int:
    cfg = load_config()
    try:
        cfg.resolve_api_key(required=True)
    except RuntimeError as exc:
        console.print(f"[red]{exc}[/red]")
        return 1

    # Resolve candidates
    if args.candidate:
        candidates = [resolve_candidate_spec(tok, cfg) for tok in args.candidate]
    else:
        candidates = default_comparison_candidates(cfg)

    # Resolve judges
    judges = list(cfg.roles.judge_panel)
    if args.judge_limit is not None:
        judges = judges[: max(1, args.judge_limit)]

    event_bus = FlywheelEventBus(
        events_path=cfg.events_jsonl_path,
        cycles_path=cfg.cycles_jsonl_path,
    )
    cycle_store = CycleStore(cfg.cycles_jsonl_path)
    existing_cycles = cycle_store.list_cycles()
    current_cycle = max(1, len(existing_cycles)) if existing_cycles else 1

    event_bus.emit(
        stage="m4_eval",
        event_type="stage_start",
        cycle_id=current_cycle,
        version=args.version,
        message=(
            f"[CLI] Starting M4 evaluation: candidates={[c.candidate_id for c in candidates]}, "
            f"judges={len(judges)}, benchmarks={args.benchmark or 'ALL'}"
        ),
        payload={"candidates": [c.candidate_id for c in candidates]},
    )

    def _on_phase(phase: str, msg: str) -> None:
        console.print(f"[bold cyan]{msg}[/bold cyan]")
        event_bus.emit(
            stage="m4_eval",
            event_type="log",
            cycle_id=current_cycle,
            version=args.version,
            message=f"[CLI/{phase}] {msg}",
        )

    def _on_prog(phase: str, cur: int, tot: int, msg: str, usage: Optional[TokenUsage]) -> None:
        if cur == 1 or cur == tot or cur % 5 == 0:
            console.print(f"  [dim][{phase} {cur}/{tot}][/dim] {rich_escape(msg)}")
        event_bus.emit(
            stage="m4_eval",
            event_type="progress",
            cycle_id=current_cycle,
            version=args.version,
            current=cur,
            total=tot,
            usage=usage,
            message=f"[{phase}] {msg}",
            payload={"phase": phase},
        )

    try:
        report, run_dir = asyncio.run(
            run_full_m4_evaluation(
                cfg,
                benchmark_ids=args.benchmark or None,
                candidates=candidates,
                judges=judges,
                run_id=args.run_id,
                pass_threshold=args.pass_threshold,
                concurrency=args.concurrency,
                max_instances_per_benchmark=args.max_instances_per_benchmark,
                eval_temperature=args.temperature,
                use_latest_spec_rubrics=args.use_latest_spec_rubrics,
                on_phase=_on_phase,
                on_progress=_on_prog,
            )
        )
    except Exception as exc:
        console.print(f"[red]M4 evaluation failed: {exc}[/red]")
        event_bus.emit(
            stage="m4_eval",
            event_type="stage_error",
            cycle_id=current_cycle,
            version=args.version,
            message=f"[CLI] M4 evaluation failed: {exc}",
        )
        return 1

    _render_eval_report_console(report)
    console.print(
        f"[bold green]Saved M4 evaluation artifacts to:[/bold green] {run_dir} "
        f"(report.json, verdicts.jsonl, report.md)"
    )

    event_bus.emit(
        stage="m4_eval",
        event_type="stage_complete",
        cycle_id=current_cycle,
        version=args.version,
        usage=report.total_usage,
        message=(
            f"[CLI] M4 evaluation `{report.run_id}` complete: "
            + ", ".join(
                f"{cs.candidate_id}={cs.overall_pass_rate * 100:.1f}%"
                for cs in report.candidate_summaries
            )
        ),
        payload={"run_id": report.run_id},
    )

    if args.record_cycle:
        target_cid = args.cycle_id or current_cycle
        snap = build_cycle_snapshot_from_artifacts(
            cfg,
            cycle_id=target_cid,
            version=args.version,
            run_mode="full",
            eval_report=report,
            eval_candidate_id=args.baseline_candidate,
        )
        cycle_store.append_cycle(snap, event_bus=event_bus)
        console.print(
            f"[bold cyan]Recorded Cycle #{snap.cycle_id}[/bold cyan] "
            f"(pass_rate={snap.overall_pass_rate * 100:.1f}%) in {cfg.cycles_jsonl_path}"
            if snap.overall_pass_rate is not None
            else f"[bold cyan]Recorded Cycle #{snap.cycle_id}[/bold cyan] in {cfg.cycles_jsonl_path}"
        )

    return 0


def _cmd_inspect_eval(args: argparse.Namespace) -> int:
    cfg = load_config()
    if not args.run_id:
        runs = list_eval_runs(cfg.eval_runs_dir)
        if not runs:
            console.print(
                f"[yellow]No M4 evaluation runs found under {cfg.eval_runs_dir}. Run `tracedance eval` first.[/yellow]"
            )
            return 1
        table = Table(title=f"M4 Evaluation Runs ({len(runs)} total)")
        table.add_column("Run ID", style="cyan", no_wrap=True)
        table.add_column("Instances", justify="right")
        table.add_column("Candidates & Pass Rates")
        table.add_column("Judges", justify="right")
        table.add_column("Est. Cost", justify="right")
        table.add_column("Created At", style="dim")
        for r in reversed(runs):
            c_summary = " | ".join(
                f"{cs.label}: {cs.overall_pass_rate * 100:.1f}% (μ={cs.mean_score:.2f})"
                for cs in r.candidate_summaries
            )
            table.add_row(
                r.run_id,
                str(r.total_instances),
                c_summary,
                str(len(r.judge_panel)),
                f"${r.total_usage.estimated_cost_usd:.4f}",
                r.created_at[:19],
            )
        console.print(table)
        return 0

    run_dir = cfg.eval_runs_dir / args.run_id
    if not run_dir.is_dir():
        console.print(f"[red]Evaluation run not found: {run_dir}[/red]")
        return 1
    report = load_eval_run(run_dir)

    if args.show:
        matches = [
            v
            for v in report.verdicts
            if args.show == v.instance_id or args.show in v.instance_id
        ]
        if not matches:
            console.print(f"[red]Instance `{args.show}` not found in run `{args.run_id}`.[/red]")
            return 1
        target_id = matches[0].instance_id
        case_vs = [v for v in report.verdicts if v.instance_id == target_id]
        console.print(
            Panel.fit(
                f"Instance: [cyan]{target_id}[/cyan] | Spec: [bold]{case_vs[0].spec_id}[/bold] | "
                f"Frame: [magenta]{case_vs[0].frame}[/magenta] | Task: {case_vs[0].source_task_id}",
                title="M4 Case Side-by-Side Dissection",
            )
        )
        for v in case_vs:
            badge = "[bold green]PASS[/bold green]" if v.passed else f"[bold red]FAIL ({v.failure_attribution})[/bold red]"
            body_lines = [
                f"Status: {badge} | Mean Score: [bold]{v.mean_score:.2f}/5[/bold] | First Action: [cyan]{v.first_action_type}[/cyan] ({v.first_action_category})",
            ]
            if v.response_content:
                body_lines.append(f"\n[bold]Reply:[/bold]\n{rich_escape(v.response_content[:800])}")
            for tc in v.response_tool_calls:
                body_lines.append(
                    f"\n[bold cyan]Tool Call:[/bold cyan] {rich_escape(tc.name)}({rich_escape(tc.raw_arguments[:400])})"
                )
            body_lines.append("\n[bold]Judge Panel Scores:[/bold]")
            for js in v.scores:
                body_lines.append(
                    f"  - {js.judge_name} ({js.model}, Label {js.presented_label or '?'}): "
                    f"[bold]{js.score}/5[/bold] [{js.failure_attribution}] — {rich_escape(js.reasoning)}"
                )
            console.print(
                Panel("\n".join(body_lines), title=f"Candidate: {v.candidate_id} ({v.candidate_model})")
            )
        return 0

    _render_eval_report_console(report)
    return 0


def _render_gate_report_console(gate) -> None:
    badge = "[bold green]PASS[/bold green]" if gate.gate_status == "pass" else "[bold red]FAIL[/bold red]"
    console.print(
        Panel.fit(
            f"Gate ID: [cyan]{gate.gate_id}[/cyan] | Verdict: {badge}\n"
            f"Comparison: [bold]{gate.baseline_version}[/bold] ({gate.overall_baseline_pass_rate*100:.1f}%, μ={gate.overall_baseline_mean_score:.2f}) "
            f"→ [bold]{gate.candidate_version}[/bold] ({gate.overall_candidate_pass_rate*100:.1f}%, μ={gate.overall_candidate_mean_score:.2f}, "
            f"Δ={gate.overall_delta_pass_rate*100:+.1f}pp)\n"
            f"Benchmarks: fixed={len(gate.fixed_benchmark_ids)}, dynamic={len(gate.dynamic_benchmark_ids)} | "
            f"Instances: {gate.total_instances} | Cost: ${gate.total_usage.estimated_cost_usd:.4f}",
            title="M5 Regression Gate Report",
        )
    )

    ctbl = Table(title="Gate Checks")
    ctbl.add_column("Check", style="cyan")
    ctbl.add_column("Status", justify="center")
    ctbl.add_column("Detail")
    for ch in gate.checks:
        st = "[green]PASS[/green]" if ch.passed else "[red]FAIL[/red]"
        ctbl.add_row(ch.title, st, rich_escape(ch.detail))
    console.print(ctbl)

    dtbl = Table(title="Per-Behavior Diff (Fixed Regression + Dynamic New)")
    dtbl.add_column("Spec ID", style="cyan")
    dtbl.add_column("Bucket", style="dim")
    dtbl.add_column("Frame", style="magenta")
    dtbl.add_column("Target", justify="center")
    dtbl.add_column("N", justify="right")
    dtbl.add_column("Baseline", justify="right")
    dtbl.add_column("Candidate", justify="right")
    dtbl.add_column("Δ Pass", justify="right")
    dtbl.add_column("Δ μ", justify="right")
    dtbl.add_column("Status", justify="center")
    for row in gate.spec_diffs:
        d_color = "green" if row.delta_pass_rate > 0 else ("red" if row.delta_pass_rate < 0 else "dim")
        st = (
            "[bold red]REGRESSED[/bold red]"
            if row.regressed
            else ("[bold green]IMPROVED[/bold green]" if row.improved else "[dim]STABLE[/dim]")
        )
        dtbl.add_row(
            row.spec_id,
            row.suite_bucket,
            row.frame.upper(),
            "TARGET" if row.is_target else "-",
            str(row.count),
            f"{row.baseline_pass_rate*100:.1f}% ({row.baseline_passed}/{row.count})",
            f"{row.candidate_pass_rate*100:.1f}% ({row.candidate_passed}/{row.count})",
            f"[{d_color}]{row.delta_pass_rate*100:+.1f}pp[/{d_color}]",
            f"{row.delta_mean_score:+.2f}",
            st,
        )
    console.print(dtbl)


def _cmd_improve(args: argparse.Namespace) -> int:
    cfg = load_config()
    if args.from_eval:
        eval_report = load_eval_run(cfg.eval_runs_dir / args.from_eval)
    else:
        runs = list_eval_runs(cfg.eval_runs_dir)
        if not runs:
            console.print("[red]No M4 evaluation runs found. Run `tracedance eval` first.[/red]")
            return 1
        eval_report = runs[-1]

    event_bus = FlywheelEventBus(cfg.events_jsonl_path, cfg.cycles_jsonl_path)
    cycle_store = CycleStore(cfg.cycles_jsonl_path)
    current_cycle = max(1, len(cycle_store.list_cycles()))

    # 1. Generate v{k+1} draft profile via Strong Model (unless --export-only)
    if not args.export_only:
        cfg.resolve_api_key(required=True)
        event_bus.emit(
            stage="m5_improve",
            event_type="stage_start",
            cycle_id=current_cycle,
            version=args.target_version or "v2",
            message=f"[CLI] Diagnosing `{eval_report.run_id}` and synthesizing next AgentProfile draft...",
        )
        proposal, prop_path, prof_path = asyncio.run(
            generate_improvement_proposal(
                cfg,
                eval_report=eval_report,
                baseline_version=args.baseline_version,
                proposed_version=args.target_version,
                baseline_candidate_id=args.baseline_candidate,
                target_spec_ids=args.target_spec or None,
                max_targets=args.max_targets,
                model_override=args.model,
                temperature_override=args.temperature,
            )
        )
        prof = proposal.proposed_profile
        console.print(
            Panel.fit(
                f"Proposal: [cyan]{proposal.proposal_id}[/cyan]\n"
                f"Upgrade: [bold]{proposal.baseline_version}[/bold] → [bold green]{proposal.proposed_version}[/bold green] "
                f"(model={prof.model}, temp={prof.temperature})\n"
                f"Targets: {', '.join(t.spec_id for t in proposal.target_specs)}\n"
                f"Diagnosis: {rich_escape(proposal.diagnosis_summary)}\n"
                f"Draft Profile YAML: [underline]{prof_path}[/underline]\n"
                f"Proposal Report: [underline]{prop_path}[/underline]\n"
                f"Cost: {proposal.usage.total_tokens:,} tokens (${proposal.usage.estimated_cost_usd:.5f})",
                title="M5 Semi-Automatic Improvement Draft",
            )
        )
        gtbl = Table(title=f"Proposed Guardrails ({len(prof.guardrail_patches)}) & Tool Guidance ({len(prof.tool_guidance_patches)})")
        gtbl.add_column("Kind", style="magenta", no_wrap=True)
        gtbl.add_column("Patch Rule")
        for g in prof.guardrail_patches:
            gtbl.add_row("guardrail", rich_escape(g))
        for t in prof.tool_guidance_patches:
            gtbl.add_row("tool_guidance", rich_escape(t))
        for h in proposal.harness_recommendations:
            gtbl.add_row("harness_rec", rich_escape(h))
        console.print(gtbl)

        event_bus.emit(
            stage="m5_improve",
            event_type="stage_complete",
            cycle_id=current_cycle,
            version=proposal.proposed_version,
            usage=proposal.usage,
            message=f"[CLI] Drafted `{proposal.proposed_version}` ({len(prof.guardrail_patches)} guardrails, {len(prof.tool_guidance_patches)} tool patches)",
        )

    # 2. Export SFT / DPO / Rubric-RL datasets (unless --propose-only)
    if not args.propose_only:
        eval_ids = args.export_eval_runs or [eval_report.run_id]
        manifest, export_dir = export_training_datasets(
            cfg,
            eval_run_ids=eval_ids,
            export_id=args.export_id,
            min_chosen_score=args.min_chosen_score,
            max_rejected_score=args.max_rejected_score,
            min_score_gap=args.min_score_gap,
            include_source_rejected=not args.no_source_rejected,
        )
        audit_badge = "[green]PASS[/green]" if manifest.secret_audit_passed else "[red]FAIL[/red]"
        console.print(
            Panel.fit(
                f"Export ID: [cyan]{manifest.export_id}[/cyan]\n"
                f"SFT Samples: [bold green]{manifest.sft_count}[/bold green] | "
                f"DPO Pairs: [bold cyan]{manifest.dpo_count}[/bold cyan] (source-violated fallback: {manifest.source_rejected_pairs_count}) | "
                f"Rubric-RL Items: [bold magenta]{manifest.rubric_rl_count}[/bold magenta]\n"
                f"Secret Leak Audit: {audit_badge}\n"
                f"Output Dir: [underline]{export_dir}[/underline]",
                title="M5 Training Data Export (SFT / DPO / Rubric-RL)",
            )
        )
        event_bus.emit(
            stage="m5_improve",
            event_type="log",
            cycle_id=current_cycle,
            version=args.target_version or args.baseline_version,
            message=f"[CLI] Exported training data `{manifest.export_id}`: SFT={manifest.sft_count}, DPO={manifest.dpo_count}, RL={manifest.rubric_rl_count}",
        )

    return 0


def _cmd_gate(args: argparse.Namespace) -> int:
    cfg = load_config()
    if args.list:
        gates = list_gate_reports(cfg.gates_dir)
        if not gates:
            console.print(f"[yellow]No M5 gate reports found in {cfg.gates_dir}.[/yellow]")
            return 1
        tbl = Table(title=f"M5 Regression Gate History ({len(gates)})")
        tbl.add_column("Gate ID", style="cyan")
        tbl.add_column("Comparison")
        tbl.add_column("Verdict", justify="center")
        tbl.add_column("Overall Diff", justify="right")
        tbl.add_column("Target Diff", justify="right")
        tbl.add_column("Regressed", justify="right")
        for g in reversed(gates):
            st = "[green]PASS[/green]" if g.gate_status == "pass" else "[red]FAIL[/red]"
            t_diff = f"{g.target_delta_pass_rate*100:+.1f}pp" if g.target_delta_pass_rate is not None else "—"
            tbl.add_row(
                g.gate_id,
                f"{g.baseline_version} → {g.candidate_version}",
                st,
                f"{g.overall_baseline_pass_rate*100:.1f}% → {g.overall_candidate_pass_rate*100:.1f}% ({g.overall_delta_pass_rate*100:+.1f}pp)",
                t_diff,
                str(len(g.regressed_specs)),
            )
        console.print(tbl)
        return 0

    if not args.from_eval:
        cfg.resolve_api_key(required=True)

    event_bus = FlywheelEventBus(cfg.events_jsonl_path, cfg.cycles_jsonl_path)
    cycle_store = CycleStore(cfg.cycles_jsonl_path)
    target_cycle_id = args.cycle_id or cycle_store.next_cycle_id()

    event_bus.emit(
        stage="m5_gate",
        event_type="stage_start",
        cycle_id=target_cycle_id,
        version=args.candidate.replace("profile:", ""),
        message=f"[CLI] Running M5 Regression Gate: {args.baseline} vs {args.candidate}",
    )

    def _on_phase(phase: str, msg: str) -> None:
        console.print(f"[bold cyan]{msg}[/bold cyan]")
        event_bus.emit(
            stage="m4_eval",
            event_type="log",
            cycle_id=target_cycle_id,
            version=args.candidate.replace("profile:", ""),
            message=f"[Gate/{phase}] {msg}",
        )

    def _on_prog(phase: str, cur: int, tot: int, msg: str, u: Optional[TokenUsage]) -> None:
        if cur == 1 or cur == tot or cur % 5 == 0:
            console.print(f"  [dim][{phase} {cur}/{tot}][/dim] {rich_escape(msg)}")
        event_bus.emit(
            stage="m4_eval",
            event_type="progress",
            cycle_id=target_cycle_id,
            version=args.candidate.replace("profile:", ""),
            current=cur,
            total=tot,
            usage=u,
            message=f"[Gate/{phase}] {msg}",
        )

    ood_report = load_eval_run(cfg.eval_runs_dir / args.ood_eval) if args.ood_eval else None
    gate, eval_report, gate_dir = asyncio.run(
        run_regression_gate(
            cfg,
            baseline_spec=args.baseline,
            candidate_spec=args.candidate,
            target_spec_ids=args.target_spec or None,
            fixed_benchmark_ids=args.benchmark or None,
            dynamic_benchmark_ids=args.dynamic_benchmark or None,
            from_eval_run_id=args.from_eval,
            run_id=args.run_id,
            gate_id=args.gate_id,
            pass_threshold=args.pass_threshold,
            concurrency=args.concurrency,
            judge_limit=args.judge_limit,
            max_instances_per_benchmark=args.max_instances_per_benchmark,
            eval_temperature=args.temperature,
            use_latest_spec_rubrics=args.use_latest_spec_rubrics,
            ood_eval_report=ood_report,
            min_ood_retention_rate=args.min_ood_retention,
            on_phase=_on_phase,
            on_progress=_on_prog,
        )
    )
    _render_gate_report_console(gate)
    console.print(f"[bold green]Saved Gate report to:[/bold green] {gate_dir}")

    event_bus.emit(
        stage="m5_gate",
        event_type="stage_complete",
        cycle_id=target_cycle_id,
        version=gate.candidate_version,
        usage=gate.total_usage,
        message=f"[CLI] {gate.summary}",
    )

    if args.export_training:
        manifest, export_dir = export_training_datasets(
            cfg,
            eval_reports=[eval_report],
            export_id=f"gate_{gate.gate_id}",
        )
        console.print(
            f"[bold cyan]Exported training assets:[/bold cyan] SFT={manifest.sft_count}, "
            f"DPO={manifest.dpo_count}, RL={manifest.rubric_rl_count} -> {export_dir}"
        )

    if args.record_cycle:
        snap = build_cycle_snapshot_from_artifacts(
            cfg,
            cycle_id=target_cycle_id,
            version=gate.candidate_version,
            run_mode=args.run_mode,
            optimization_summary=gate.summary,
            eval_report=eval_report,
            eval_candidate_id=gate.candidate_candidate_id,
        )
        snap.gate_status = gate.gate_status
        cycle_store.append_cycle(snap, event_bus=event_bus)
        console.print(
            f"[bold cyan]Recorded Cycle #{snap.cycle_id}[/bold cyan] ({snap.version}, "
            f"pass={snap.overall_pass_rate*100:.1f}%, gate={snap.gate_status}) in {cfg.cycles_jsonl_path}"
            if snap.overall_pass_rate is not None
            else f"[bold cyan]Recorded Cycle #{snap.cycle_id}[/bold cyan] in {cfg.cycles_jsonl_path}"
        )

    return 0 if gate.gate_status == "pass" else 2


def _cmd_run_cycle(args: argparse.Namespace) -> int:
    cfg = load_config()
    cfg.resolve_api_key(required=True)
    console.print(
        Panel.fit(
            f"Running Full Closed-Loop Flywheel Cycle\n"
            f"Upgrade: [bold]{args.parent_version}[/bold] → [bold green]{args.version}[/bold green] | "
            f"Mode: [yellow]{args.preset}[/yellow] | Concurrency: {args.concurrency}\n"
            f"Optional Mining Query: {rich_escape(args.mine_query or args.mine_spec or '(none)')}",
            title="TraceDance M5 Closed-Loop Cycle Orchestrator",
        )
    )

    res = asyncio.run(
        run_flywheel_cycle(
            cfg,
            version=args.version,
            parent_version=args.parent_version,
            run_mode=args.preset,
            mine_query=args.mine_query,
            mine_spec_id=args.mine_spec,
            target_spec_ids=args.target_spec or None,
            concurrency=args.concurrency,
            judge_limit=args.judge_limit,
            max_instances_per_benchmark=args.max_instances_per_benchmark,
            skip_m1=args.skip_m1,
            skip_m2_m3=args.skip_m2_m3,
            auto_draft_next=args.auto_draft_next,
            cycle_id=args.cycle_id,
            on_log=lambda m: console.print(f"  [dim]{rich_escape(m)}[/dim]"),
        )
    )
    gate_dict = res["gate_report"]
    exp_dict = res["export_manifest"]
    snap_dict = res["cycle_snapshot"]
    console.print(
        Panel.fit(
            f"[bold green]Cycle #{res['cycle_id']} Complete![/bold green]\n"
            f"Gate: [bold]{gate_dict['gate_status'].upper()}[/bold] — {rich_escape(gate_dict['summary'])}\n"
            f"M1 Traces: {res['m1_sessions']} | Dynamic Benchmarks: {res['dynamic_benchmark_ids']}\n"
            f"Training Export: SFT={exp_dict['sft_count']} (cum {snap_dict['cumulative_sft_samples']}), "
            f"DPO={exp_dict['dpo_count']} (cum {snap_dict['cumulative_dpo_pairs']}), RL={exp_dict['rubric_rl_count']}\n"
            f"Cycle Ledger updated: {cfg.cycles_jsonl_path}",
            title=f"Cycle #{res['cycle_id']} Summary",
        )
    )
    return 0 if gate_dict["gate_status"] == "pass" else 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tracedance",
        description="TraceDance Agent Data Flywheel CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # M1: list-tasks
    p_list = sub.add_parser("list-tasks", help="List available sandbox tasks")
    p_list.add_argument("--category", default=None, help="Filter by task category")

    # M1: run-agent
    p_run = sub.add_parser("run-agent", help="Run CodingAgent on sandbox tasks to collect traces")
    p_run.add_argument("--task-id", action="append", default=None, help="Run specific task ID (repeatable)")
    p_run.add_argument("--preset", choices=["fast_demo", "full"], default=None, help="Task selection preset (fast_demo=6 tasks, full=24 tasks)")
    p_run.add_argument("--category", default=None, help="Run all tasks in a category")
    p_run.add_argument("--all", action="store_true", help="Run all tasks in configs/tasks/")
    p_run.add_argument("--limit", type=int, default=None, help="Limit number of tasks")
    p_run.add_argument("--version", default="v1_baseline", help="Agent version tag (trace subfolder)")
    p_run.add_argument("--role", default="source_agent", help="Model role from configs/models.yaml")
    p_run.add_argument("--concurrency", type=int, default=3, help="Concurrent sandbox tasks")
    p_run.add_argument("--output-dir", default=None, help="Custom trace output directory")
    p_run.add_argument("--keep-sandbox", action="store_true", help="Keep sandbox folders after completion")
    p_run.add_argument("--record-cycle", action="store_true", help="Append a new CycleSnapshot to data/flywheel/cycles.jsonl on completion")

    # M1: inspect-traces
    p_insp = sub.add_parser("inspect-traces", help="Inspect collected JSONL traces and audit redaction")
    p_insp.add_argument("--version", default="v1_baseline", help="Trace version subfolder")
    p_insp.add_argument("--dir", default=None, help="Explicit trace directory path")
    p_insp.add_argument("--show", default=None, help="Show detailed event timeline by index (1-based) or task_id")

    # M2: list-catalog
    sub.add_parser("list-catalog", help="List built-in catalog and saved synthesized behavior specs")

    # M2: mine
    p_mine = sub.add_parser("mine", help="[M2] Mine behavioral events via Anchor-and-Confirm / Synthesis Loop")
    p_mine.add_argument("--query", default=None, help="Natural language mining query")
    p_mine.add_argument("--spec", default=None, help="Run a specific catalog or saved spec_id directly")
    p_mine.add_argument("--version", default="v1_baseline", help="Trace version subfolder")
    p_mine.add_argument("--dir", default=None, help="Explicit trace directory path")
    p_mine.add_argument("--force-synthesize", action="store_true", help="Bypass catalog matcher and force Anchor Synthesis Loop")
    p_mine.add_argument("--max-rounds", type=int, default=5, help="Max Anchor Synthesis Loop revision rounds")
    p_mine.add_argument("--min-confirm-rate", type=float, default=0.25, help="Minimum Fast-Model confirmation rate for synthesis acceptance")
    p_mine.add_argument("--min-confirmed", type=int, default=3, help="Minimum confirmed hits for synthesis acceptance")
    p_mine.add_argument("--sample-size", type=int, default=12, help="Trial sample size per synthesis round")
    p_mine.add_argument("--max-confirm", type=int, default=None, help="Cap number of candidate hits sent to Fast Model")
    p_mine.add_argument("--skip-confirm", action="store_true", help="Run CPU anchor only (0 tokens, skip Fast Model)")
    p_mine.add_argument("--save-report", default=None, help="Optional JSON path to save full MiningReport")

    # M2: eval-efficiency (Figure 4a)
    p_eff = sub.add_parser("eval-efficiency", help="[M2] Compare Anchor-and-Confirm vs Keyword+Confirm vs Full LLM Scan (Figure 4a)")
    p_eff.add_argument("--spec", required=True, help="Catalog or synthesized spec_id to evaluate")
    p_eff.add_argument("--version", default="v1_baseline", help="Trace version subfolder")
    p_eff.add_argument("--dir", default=None, help="Explicit trace directory path")
    p_eff.add_argument("--token-budget", type=int, default=30000, help="Token budget per retrieval strategy")
    p_eff.add_argument("--save-report", default=None, help="Optional JSON path to save EfficiencyComparisonReport")

    # M2.5: ui
    p_ui = sub.add_parser("ui", help="[M2.5] Launch local FastAPI + SSE + ECharts Web Console")
    p_ui.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    p_ui.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    p_ui.add_argument("--no-open", action="store_true", help="Do not auto-open the system browser")
    p_ui.add_argument("--log-level", default="info", choices=["debug", "info", "warning", "error"], help="Uvicorn log level")

    # M3: build
    p_build = sub.add_parser("build", help="[M3] Truncate decision points and build versioned benchmarks")
    p_build.add_argument("--from-report", default=None, help="Build directly from an existing M2 MiningReport JSON (0 extra tokens)")
    p_build.add_argument("--spec", action="append", default=None, help="Build benchmark for specific spec_id (repeatable)")
    p_build.add_argument("--all-specs", action="store_true", help="Build benchmarks for all catalog + saved synthesized specs")
    p_build.add_argument("--query", default=None, help="Run M2 NL mining query and build benchmark from results")
    p_build.add_argument("--version", default="v1_baseline", help="Source trace version subfolder")
    p_build.add_argument("--dir", default=None, help="Explicit source trace directory path")
    p_build.add_argument("--suite-version", default="v1", help="Benchmark suite version tag (default: v1)")
    p_build.add_argument("--benchmark-id", default=None, help="Explicit benchmark_id (single-spec builds only)")
    p_build.add_argument("--only-violated", action="store_true", help="Include only instances where source_violated=True")
    p_build.add_argument("--allow-harness-forced", action="store_true", help="Do not filter harness-forced wrap-up turns")
    p_build.add_argument("--max-per-session", type=int, default=None, help="Cap instances per session")
    p_build.add_argument("--max-confirm", type=int, default=None, help="Cap Fast-Model confirmation calls during live mining")
    p_build.add_argument("--skip-confirm", action="store_true", help="Use CPU anchor hits directly without Fast-Model confirmation")
    p_build.add_argument("--record-cycle", action="store_true", help="Update current CycleSnapshot in data/flywheel/cycles.jsonl")

    # M3: inspect-benchmark
    p_ibm = sub.add_parser("inspect-benchmark", help="[M3] Inspect built benchmarks, cut points, and rubrics")
    p_ibm.add_argument("--id", default=None, help="Benchmark ID under data/benchmarks/ (omit to list all)")
    p_ibm.add_argument("--show", default=None, help="Show detailed side-by-side view for instance index (1-based) or instance_id")

    # M4: eval
    p_eval = sub.add_parser("eval", help="[M4] Run decision-point continuation evaluation with Judge Panel")
    p_eval.add_argument("--benchmark", action="append", default=None, help="Specific benchmark_id(s) to evaluate (default: all built benchmarks)")
    p_eval.add_argument("--candidate", action="append", default=None, help="Candidate model/role/profile (e.g. deepseek-chat, deepseek-reasoner, profile:v1_baseline). Default: deepseek-chat vs deepseek-reasoner")
    p_eval.add_argument("--run-id", default=None, help="Explicit run_id (reuse same ID to resume from JSONL checkpoints)")
    p_eval.add_argument("--version", default="v1_baseline", help="Agent version associated with this run (for telemetry & CycleSnapshot)")
    p_eval.add_argument("--baseline-candidate", default=None, help="Candidate ID/model written to CycleSnapshot (default: deepseek-chat / matching profile)")
    p_eval.add_argument("--pass-threshold", type=float, default=4.0, help="Mean Judge Panel score required to Pass (default: 4.0)")
    p_eval.add_argument("--concurrency", type=int, default=4, help="Max concurrent continuation / judge API requests")
    p_eval.add_argument("--max-instances-per-benchmark", type=int, default=None, help="Optional cap per benchmark for quick smoke tests")
    p_eval.add_argument("--judge-limit", type=int, default=None, help="Optional limit on number of judges from judge_panel")
    p_eval.add_argument("--temperature", type=float, default=None, help="Override continuation temperature for non-reasoner candidates (e.g. 0.0 for deterministic eval)")
    p_eval.add_argument("--use-latest-spec-rubrics", action="store_true", help="Load latest rubrics from catalog/data/specs in memory without modifying benchmark files")
    p_eval.add_argument("--record-cycle", action="store_true", help="Write evaluation metrics into CycleSnapshot in data/flywheel/cycles.jsonl")
    p_eval.add_argument("--cycle-id", type=int, default=None, help="Optional explicit cycle_id when --record-cycle is set")

    # M4: inspect-eval
    p_ie = sub.add_parser("inspect-eval", help="[M4] Inspect M4 evaluation runs, diagnostics, and per-case verdicts")
    p_ie.add_argument("--run-id", default=None, help="Evaluation run_id under data/eval_runs/ (omit to list all)")
    p_ie.add_argument("--show", default=None, help="Show detailed side-by-side dissection for a specific instance_id")

    # M5: improve (semi-automatic draft proposal + SFT/DPO/Rubric-RL export)
    p_imp = sub.add_parser("improve", help="[M5] Diagnose M4 failures, draft v{k+1} AgentProfile, and export SFT/DPO/Rubric-RL data")
    p_imp.add_argument("--from-eval", default=None, help="Source M4 eval run_id (default: latest eval run)")
    p_imp.add_argument("--baseline-version", default="v1_baseline", help="Current baseline AgentProfile version (default: v1_baseline)")
    p_imp.add_argument("--target-version", default=None, help="Proposed next version tag (default: auto-increment e.g. v2)")
    p_imp.add_argument("--baseline-candidate", default=None, help="Specific candidate_id in eval run to diagnose")
    p_imp.add_argument("--target-spec", action="append", default=None, help="Target weak spec_id(s) to focus on (repeatable; default: auto top-3 weakest)")
    p_imp.add_argument("--max-targets", type=int, default=3, help="Max auto-selected weak target specs (default: 3)")
    p_imp.add_argument("--model", default=None, help="Optional model override for proposed profile (e.g. deepseek-chat / deepseek-reasoner)")
    p_imp.add_argument("--temperature", type=float, default=None, help="Optional temperature override for proposed profile")
    p_imp.add_argument("--propose-only", action="store_true", help="Only generate v{k+1} draft profile (skip training data export)")
    p_imp.add_argument("--export-only", action="store_true", help="Only export SFT/DPO/Rubric-RL training data (skip Strong Model proposal)")
    p_imp.add_argument("--export-eval-runs", action="append", default=None, help="Eval run_id(s) to include in training export")
    p_imp.add_argument("--export-id", default=None, help="Custom export bundle ID under data/training_exports/")
    p_imp.add_argument("--min-chosen-score", type=float, default=4.0, help="Min mean judge score for SFT/DPO Chosen (default: 4.0)")
    p_imp.add_argument("--max-rejected-score", type=float, default=2.5, help="Max mean judge score for DPO Rejected (default: 2.5)")
    p_imp.add_argument("--min-score-gap", type=float, default=1.5, help="Min (chosen - rejected) score gap for DPO pairs (default: 1.5)")
    p_imp.add_argument("--no-source-rejected", action="store_true", help="Do not use source-model violated turns as DPO rejected fallback")

    # M5: gate (v{k} vs v{k+1} regression gate across fixed + dynamic benchmarks)
    p_gate = sub.add_parser("gate", help="[M5] Run v{k} vs v{k+1} Regression Gate across fixed + dynamic benchmarks")
    p_gate.add_argument("--list", action="store_true", help="List persisted Regression Gate reports")
    p_gate.add_argument("--baseline", default="profile:v1_baseline", help="Baseline candidate spec (default: profile:v1_baseline)")
    p_gate.add_argument("--candidate", default="profile:v2", help="Upgraded candidate spec (default: profile:v2)")
    p_gate.add_argument("--from-eval", default=None, help="Reuse existing M4 eval run_id instead of running LLM evaluation")
    p_gate.add_argument("--run-id", default=None, help="Custom M4 eval run_id (for checkpoint resumption)")
    p_gate.add_argument("--gate-id", default=None, help="Custom gate_id under data/flywheel/gates/")
    p_gate.add_argument("--target-spec", action="append", default=None, help="Explicit target weak spec_id(s) (repeatable)")
    p_gate.add_argument("--benchmark", action="append", default=None, help="Fixed regression benchmark_id(s) (default: all built benchmarks)")
    p_gate.add_argument("--dynamic-benchmark", action="append", default=None, help="Dynamic new-cycle benchmark_id(s)")
    p_gate.add_argument("--pass-threshold", type=float, default=4.0, help="Judge pass threshold (default: 4.0)")
    p_gate.add_argument("--concurrency", type=int, default=6, help="Concurrent evaluation calls (default: 6)")
    p_gate.add_argument("--judge-limit", type=int, default=None, help="Optional cap on judges from judge_panel")
    p_gate.add_argument("--max-instances-per-benchmark", type=int, default=None, help="Optional cap per benchmark")
    p_gate.add_argument("--temperature", type=float, default=0.0, help="Continuation temperature for deterministic gate eval (default: 0.0)")
    p_gate.add_argument("--use-latest-spec-rubrics", action="store_true", help="Load latest rubrics from catalog/data/specs in memory")
    p_gate.add_argument("--ood-eval", default=None, help="Optional Held-out OOD eval run_id for P0 OOD gain retention check")
    p_gate.add_argument("--min-ood-retention", type=float, default=0.70, help="Minimum OOD gain retention rate (default: 0.70)")
    p_gate.add_argument("--export-training", action="store_true", help="Also export SFT/DPO/Rubric-RL datasets from this gate evaluation")
    p_gate.add_argument("--record-cycle", action="store_true", help="Append CycleSnapshot to data/flywheel/cycles.jsonl")
    p_gate.add_argument("--cycle-id", type=int, default=None, help="Explicit cycle_id when --record-cycle is set")
    p_gate.add_argument("--run-mode", choices=["fast_demo", "full", "custom"], default="full", help="Run mode recorded in CycleSnapshot")

    # M5: run-cycle (full closed-loop M1 -> M2 -> M3 -> M4/Gate -> Export -> CycleSnapshot)
    p_cyc = sub.add_parser("run-cycle", help="[M5] Execute one complete closed-loop flywheel cycle (M1->M2->M3->Gate->Export->CycleSnapshot)")
    p_cyc.add_argument("--version", required=True, help="Target upgraded AgentProfile version (e.g. v2, v3)")
    p_cyc.add_argument("--parent-version", default="v1_baseline", help="Parent baseline AgentProfile version (default: v1_baseline)")
    p_cyc.add_argument("--preset", choices=["fast_demo", "full"], default="fast_demo", help="M1 task subset preset (default: fast_demo)")
    p_cyc.add_argument("--mine-query", default=None, help="Optional NL mining query to discover new pitfalls in new traces")
    p_cyc.add_argument("--mine-spec", default=None, help="Optional spec_id to mine on new traces and grow dynamic benchmarks")
    p_cyc.add_argument("--target-spec", action="append", default=None, help="Target weak spec_id(s) for regression gate")
    p_cyc.add_argument("--concurrency", type=int, default=6, help="Concurrency for M1 & M4")
    p_cyc.add_argument("--judge-limit", type=int, default=None, help="Optional limit on Judge Panel size")
    p_cyc.add_argument("--max-instances-per-benchmark", type=int, default=None, help="Optional cap per benchmark")
    p_cyc.add_argument("--skip-m1", action="store_true", help="Skip M1 collection (reuse existing traces for --version)")
    p_cyc.add_argument("--skip-m2-m3", action="store_true", help="Skip M2/M3 dynamic benchmark expansion")
    p_cyc.add_argument("--auto-draft-next", action="store_true", help="Also auto-draft the next version profile after this cycle completes")
    p_cyc.add_argument("--cycle-id", type=int, default=None, help="Explicit cycle_id (default: auto-increment)")

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "list-tasks":
        return _cmd_list_tasks(args)
    if args.command == "run-agent":
        return _cmd_run_agent(args)
    if args.command == "inspect-traces":
        return _cmd_inspect_traces(args)
    if args.command == "list-catalog":
        return _cmd_list_catalog(args)
    if args.command == "mine":
        return _cmd_mine(args)
    if args.command == "eval-efficiency":
        return _cmd_eval_efficiency(args)
    if args.command == "ui":
        return _cmd_ui(args)
    if args.command == "build":
        return _cmd_build(args)
    if args.command == "inspect-benchmark":
        return _cmd_inspect_benchmark(args)
    if args.command == "eval":
        return _cmd_eval(args)
    if args.command == "inspect-eval":
        return _cmd_inspect_eval(args)
    if args.command == "improve":
        return _cmd_improve(args)
    if args.command == "gate":
        return _cmd_gate(args)
    if args.command == "run-cycle":
        return _cmd_run_cycle(args)
    return 1


if __name__ == "__main__":
    sys.exit(main())
