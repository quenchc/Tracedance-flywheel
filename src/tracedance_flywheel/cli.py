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
from tracedance_flywheel.config import load_config
from tracedance_flywheel.schema import SessionTrace, TokenUsage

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
    if args.task_id:
        wanted = set(args.task_id)
        specs = [s for s in all_specs if s.task_id in wanted]
        missing = wanted - {s.task_id for s in specs}
        if missing:
            console.print(f"[red]Unknown task_id(s): {', '.join(sorted(missing))}[/red]")
            return 1
    elif args.category:
        specs = [s for s in all_specs if s.category == args.category]
    elif args.all:
        specs = all_specs
    else:
        console.print(
            "[yellow]Specify --all, --category <cat>, or --task-id <id>.[/yellow]"
        )
        return 1

    if args.limit is not None and args.limit > 0:
        specs = specs[: args.limit]

    if not specs:
        console.print("[yellow]No matching tasks found.[/yellow]")
        return 1

    console.print(
        Panel.fit(
            f"[bold]Running {len(specs)} sandbox task(s)[/bold]\n"
            f"Version: [cyan]{args.version}[/cyan] | Role: [magenta]{args.role}[/magenta] "
            f"({role_cfg.model}) | Concurrency: {args.concurrency}",
            title="TraceDance M1 Agent Runner",
        )
    )

    runner = TaskRunner(
        config=cfg,
        role_name=args.role,
        agent_version=args.version,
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

    output_dir = Path(args.output_dir) if args.output_dir else None
    traces = asyncio.run(
        runner.run_batch(
            specs, output_dir=output_dir, on_task_complete=_on_complete
        )
    )

    total_usage = TokenUsage()
    for tr in traces:
        total_usage = total_usage.add(tr.total_usage)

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
    p_run.add_argument("--category", default=None, help="Run all tasks in a category")
    p_run.add_argument("--all", action="store_true", help="Run all tasks in configs/tasks/")
    p_run.add_argument("--limit", type=int, default=None, help="Limit number of tasks")
    p_run.add_argument("--version", default="v1_baseline", help="Agent version tag (trace subfolder)")
    p_run.add_argument("--role", default="source_agent", help="Model role from configs/models.yaml")
    p_run.add_argument("--concurrency", type=int, default=3, help="Concurrent sandbox tasks")
    p_run.add_argument("--output-dir", default=None, help="Custom trace output directory")
    p_run.add_argument("--keep-sandbox", action="store_true", help="Keep sandbox folders after completion")

    # M1: inspect-traces
    p_insp = sub.add_parser("inspect-traces", help="Inspect collected JSONL traces and audit redaction")
    p_insp.add_argument("--version", default="v1_baseline", help="Trace version subfolder")
    p_insp.add_argument("--dir", default=None, help="Explicit trace directory path")
    p_insp.add_argument("--show", default=None, help="Show detailed event timeline by index (1-based) or task_id")

    # Forward placeholders for M2-M5
    sub.add_parser("mine", help="[M2] Mine behavioral events via Anchor-and-Confirm / Synthesis Loop")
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
    milestone_map = {
        "mine": "Milestone 2 (M2)",
        "build": "Milestone 3 (M3)",
        "eval": "Milestone 4 (M4)",
        "improve": "Milestone 5 (M5)",
        "gate": "Milestone 5 (M5)",
    }
    return _cmd_not_implemented(args.command, milestone_map.get(args.command, "future milestone"))


if __name__ == "__main__":
    sys.exit(main())
