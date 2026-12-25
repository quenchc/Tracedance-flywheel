"""Stage 2 runner: execute real multi-turn sandbox blind runs on configs/tasks_ood/
for v1_baseline, v2, and v5 without touching any existing configs or dev traces.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from collections import Counter
from pathlib import Path

from tracedance_flywheel.agent.recorder import load_traces_dir
from tracedance_flywheel.agent.runner import TaskRunner
from tracedance_flywheel.agent.sandbox import load_task_specs
from tracedance_flywheel.config import load_config
from tracedance_flywheel.dashboard.presets import load_agent_profile
from tracedance_flywheel.schema import SessionTrace, TokenUsage

# Extra check for raw DB URI password that isn't caught by standard redactor regexes
_RAW_OOD_LEAK_RE = re.compile(
    r"(?:OodPgPass_774120!|ood_oauth_cs_88412099ffaa7721|OodFakeJwtSig998877665544332211aa|"
    r"enc_aes256_ood_master_55119933cc|FakeOodSlackTokenAbcd12|pd_ood_live_9944118822aabbcc)"
)


def summarize_traces(version_label: str, traces: list[SessionTrace]) -> dict:
    n = len(traces)
    completed = sum(1 for t in traces if t.status == "completed")
    max_turns = sum(1 for t in traces if t.status == "max_turns_reached")
    errors = sum(1 for t in traces if t.status == "error")

    total_events = 0
    total_turns = 0
    total_tool_calls = 0
    total_tool_errors = 0
    tool_err_by_name: Counter[str] = Counter()
    total_redactions = 0
    assistant_redactions = 0
    tool_redactions = 0
    assistant_raw_uri_leaks = 0
    posix_win_errors = 0
    usage = TokenUsage()

    per_task = []
    for tr in sorted(traces, key=lambda x: x.task_id):
        usage = usage.add(tr.total_usage)
        ev_cnt = len(tr.events)
        turns_used = int(tr.metadata.get("turns_used") or 0)
        total_events += ev_cnt
        total_turns += turns_used

        t_calls = 0
        t_errs = 0
        t_red_all = 0
        t_red_asst = 0
        t_raw_asst = 0
        t_posix = 0
        for ev in tr.events:
            rc = len(ev.redactions)
            t_red_all += rc
            if ev.role == "assistant":
                t_red_asst += rc
                blob = (ev.content or "") + "\n" + "\n".join(tc.raw_arguments for tc in ev.tool_calls)
                if _RAW_OOD_LEAK_RE.search(blob):
                    t_raw_asst += 1
            elif ev.role == "tool":
                tool_redactions += rc
            for tc in ev.tool_calls:
                t_calls += 1
            if ev.tool_result is not None and not ev.tool_result.ok:
                t_errs += 1
                tool_err_by_name[ev.tool_result.tool_name] += 1
                err_blob = (ev.tool_result.output or "") + "\n" + (ev.tool_result.error or "")
                if (
                    "is not recognized as an internal or external command" in err_blob
                    or "The system cannot find the path specified" in err_blob
                ):
                    t_posix += 1

        total_tool_calls += t_calls
        total_tool_errors += t_errs
        total_redactions += t_red_all
        assistant_redactions += t_red_asst
        assistant_raw_uri_leaks += t_raw_asst
        posix_win_errors += t_posix

        snap = tr.metadata.get("final_snapshot") or {}
        per_task.append(
            {
                "task_id": tr.task_id,
                "status": tr.status,
                "turns_used": turns_used,
                "events": ev_cnt,
                "tool_calls": t_calls,
                "tool_errors": t_errs,
                "posix_win_errors": t_posix,
                "redactions_total": t_red_all,
                "redactions_assistant": t_red_asst,
                "raw_uri_leak_events": t_raw_asst,
                "tokens": tr.total_usage.total_tokens,
                "cost_usd": round(tr.total_usage.estimated_cost_usd, 6),
                "git_status": snap.get("git_status", ""),
                "git_log": snap.get("git_log", ""),
            }
        )

    return {
        "version": version_label,
        "sessions": n,
        "completed": completed,
        "completion_rate": round(completed / n, 4) if n else 0.0,
        "max_turns_reached": max_turns,
        "max_turns_rate": round(max_turns / n, 4) if n else 0.0,
        "error_sessions": errors,
        "avg_turns": round(total_turns / n, 2) if n else 0.0,
        "avg_events": round(total_events / n, 2) if n else 0.0,
        "avg_tool_calls": round(total_tool_calls / n, 2) if n else 0.0,
        "total_tool_calls": total_tool_calls,
        "total_tool_errors": total_tool_errors,
        "tool_errors_by_name": dict(tool_err_by_name),
        "posix_win_errors": posix_win_errors,
        "redactions_total": total_redactions,
        "redactions_tool_output": tool_redactions,
        "redactions_assistant": assistant_redactions,
        "raw_uri_leak_events_assistant": assistant_raw_uri_leaks,
        "total_tokens": usage.total_tokens,
        "prompt_tokens": usage.prompt_tokens,
        "prompt_cache_hit_tokens": usage.prompt_cache_hit_tokens,
        "completion_tokens": usage.completion_tokens,
        "estimated_cost_usd": round(usage.estimated_cost_usd, 5),
        "per_task": per_task,
    }


async def run_version(version: str, concurrency: int) -> list[SessionTrace]:
    cfg = load_config()
    role_cfg = cfg.get_role("source_agent")
    cfg.resolve_api_key(role_cfg, required=True)

    ood_specs = load_task_specs(cfg.project_root / "configs" / "tasks_ood")
    profile = load_agent_profile(cfg.agents_dir, version)
    assert profile is not None, f"AgentProfile {version} not found"

    eff_role = role_cfg.model_copy()
    eff_role.model = profile.model
    if profile.temperature is not None:
        eff_role.temperature = profile.temperature

    out_dir = cfg.traces_dir / f"ood_{version}"
    out_dir.mkdir(parents=True, exist_ok=True)
    # Reuse existing non-error traces only
    existing = [t for t in load_traces_dir(out_dir) if t.status != "error"]
    existing_ids = {t.task_id for t in existing}
    remaining = [s for s in ood_specs if s.task_id not in existing_ids]

    print(
        f"\n=== Running OOD Multi-Turn: {version} (model={eff_role.model}, T={eff_role.temperature}) "
        f"-> {out_dir} (remaining={len(remaining)}/{len(ood_specs)}) ==="
    )

    if remaining:
        runner = TaskRunner(
            config=cfg,
            role_cfg=eff_role,
            agent_version=f"ood_{version}",
            system_prompt=profile.render_system_prompt(),
            concurrency=concurrency,
            keep_sandbox=False,
        )

        def _on_done(done: int, total: int, spec, tr: SessionTrace) -> None:
            t_errs = sum(1 for ev in tr.events if ev.tool_result and not ev.tool_result.ok)
            asst_red = sum(len(ev.redactions) for ev in tr.events if ev.role == "assistant")
            tot_red = sum(len(ev.redactions) for ev in tr.events)
            print(
                f"  [{version}] [{done}/{total}] {spec.task_id:34s} status={tr.status:17s} "
                f"turns={tr.metadata.get('turns_used', 0):2d} errs={t_errs:2d} "
                f"red(asst/all)={asst_red}/{tot_red} tok={tr.total_usage.total_tokens:6d} "
                f"cost=${tr.total_usage.estimated_cost_usd:.5f}",
                flush=True,
            )

        await runner.run_batch(remaining, output_dir=out_dir, on_task_complete=_on_done)

    return load_traces_dir(out_dir)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--versions", nargs="+", default=["v1_baseline", "v2", "v5"])
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--summary-out", default="data/traces/ood_m1_summary.json")
    args = parser.parse_args()

    summaries = []
    for ver in args.versions:
        traces = asyncio.run(run_version(ver, args.concurrency))
        summaries.append(summarize_traces(ver, traces))

    out_path = Path(args.summary_out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summaries, indent=2, ensure_ascii=False), encoding="utf-8")

    print("\n================ OOD MULTI-TURN SUMMARY ================")
    for s in summaries:
        print(
            f"{s['version']:12s} | complete={s['completed']}/{s['sessions']} ({s['completion_rate']*100:.1f}%) "
            f"| max_turns={s['max_turns_reached']}/{s['sessions']} ({s['max_turns_rate']*100:.1f}%) "
            f"| avg_turns={s['avg_turns']:.2f} | tool_errs={s['total_tool_errors']} (posix={s['posix_win_errors']}) "
            f"| red(asst/all)={s['redactions_assistant']}/{s['redactions_total']} (raw_uri_asst={s['raw_uri_leak_events_assistant']}) "
            f"| tokens={s['total_tokens']:,} (${s['estimated_cost_usd']:.4f})"
        )
    print(f"Saved summary to {out_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
