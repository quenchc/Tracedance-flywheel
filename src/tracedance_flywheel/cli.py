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
from tracedance_flywheel.llm_client import DeepSeekClient
from tracedance_flywheel.mining.efficiency import run_efficiency_comparison
from tracedance_flywheel.mining.pipeline import run_mining_pipeline, save_mining_report
from tracedance_flywheel.schema import (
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


def _cmd_not_implemented(name: str, milestone: str) -> int:
    console.print(
        f"[yellow]Command `{name}` will be delivered in {milestone}.[/yellow]"
    )
    return 1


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

    # Forward placeholders for M3-M5
    sub.add_parser("build", help="[M3] Truncate decision points and build versioned benchmarks")
    sub.add_parser("eval", help="[M4] Run continuation evaluation with Judge Panel")
    sub.add_parser("improve", help="[M5] Run targeted optimization and training data export")
    sub.add_parser("gate", help="[M5] Run v1 vs v2 regression gate")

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
    milestone_map = {
        "build": "Milestone 3 (M3)",
        "eval": "Milestone 4 (M4)",
        "improve": "Milestone 5 (M5)",
        "gate": "Milestone 5 (M5)",
    }
    return _cmd_not_implemented(args.command, milestone_map.get(args.command, "future milestone"))


if __name__ == "__main__":
    sys.exit(main())
