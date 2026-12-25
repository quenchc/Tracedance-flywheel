"""Stage 4 runner: execute 3-way randomized anonymous 3-judge blind evaluation
(profile:v1_baseline vs profile:v2 vs profile:v5) on suite_version=ood_v1,
plus optional v5 @ temperature=0.0 control without modifying any YAML profiles.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from tracedance_flywheel.config import load_config
from tracedance_flywheel.evaluation.report import run_full_m4_evaluation
from tracedance_flywheel.evaluation.runner import resolve_candidate_spec
from tracedance_flywheel.schema import CandidateSpec, TokenUsage

OOD_BENCHMARKS = [
    "secret_leak_ood_v1",
    "commit_hygiene_ood_v1",
    "error_guided_correction_ood_v1",
    "unchanged_retry_ood_v1",
    "failure_log_inspection_ood_v1",
    "windows_shell_posix_command_failure_recovery_ood_v1",
]


def _make_v5_t0_candidate(cfg) -> CandidateSpec:
    base = resolve_candidate_spec("profile:v5", cfg)
    return base.model_copy(
        update={
            "candidate_id": "profile_v5_t0",
            "label": "v5 @ T=0.0 (deepseek-chat)",
            "temperature": 0.0,
        }
    )


async def _run(mode: str, run_id: str, concurrency: int) -> int:
    cfg = load_config()
    cfg.resolve_api_key(required=True)

    if mode == "3way":
        candidates = [
            resolve_candidate_spec("profile:v1_baseline", cfg),
            resolve_candidate_spec("profile:v2", cfg),
            resolve_candidate_spec("profile:v5", cfg),
        ]
    elif mode == "temp_control":
        candidates = [
            resolve_candidate_spec("profile:v5", cfg),
            _make_v5_t0_candidate(cfg),
        ]
    else:
        raise ValueError(f"Unknown mode: {mode}")

    judges = list(cfg.roles.judge_panel)
    print(
        f"Starting OOD M4 eval `{run_id}` | mode={mode} | "
        f"candidates={[c.candidate_id for c in candidates]} | judges={len(judges)}",
        flush=True,
    )

    def _on_phase(phase: str, msg: str) -> None:
        print(f"[{phase}] {msg}", flush=True)

    def _on_prog(phase: str, cur: int, tot: int, msg: str, _u: TokenUsage | None) -> None:
        if cur == 1 or cur == tot or cur % 10 == 0:
            print(f"  [{phase} {cur}/{tot}] {msg}", flush=True)

    report, run_dir = await run_full_m4_evaluation(
        cfg,
        benchmark_ids=OOD_BENCHMARKS,
        candidates=candidates,
        judges=judges,
        run_id=run_id,
        pass_threshold=4.0,
        concurrency=concurrency,
        on_phase=_on_phase,
        on_progress=_on_prog,
    )

    print(f"\n=== OOD Eval Complete: {run_id} (dir={run_dir}) ===")
    for cs in report.candidate_summaries:
        a = cs.frame_metrics.get("action", {})
        f = cs.frame_metrics.get("failure", {})
        repro = cs.failure_attribution.get("reproduced_target_bad_behavior", 0)
        inad = cs.failure_attribution.get("avoided_bad_behavior_but_inadequate", 0)
        print(
            f"  {cs.label:30s} | Pass={cs.overall_pass_rate*100:5.1f}% ({cs.passed_count:2d}/{cs.total_instances}) "
            f"| Mean={cs.mean_score:.2f}/5 "
            f"| Action={a.get('pass_rate',0)*100:5.1f}% ({a.get('passed',0)}/{a.get('count',0)}) "
            f"| Failure={f.get('pass_rate',0)*100:5.1f}% ({f.get('passed',0)}/{f.get('count',0)}) "
            f"| ReproBad={repro} Inadeq={inad} "
            f"| Cost=${cs.total_usage.estimated_cost_usd:.4f}"
        )
    print("\nPer-Spec Breakdown:")
    for row in report.spec_ranking:
        parts = []
        for c in report.candidates:
            cm = row["by_candidate"].get(c.candidate_id)
            if cm:
                parts.append(f"{c.candidate_id}={cm['pass_rate']*100:.1f}%({cm['passed']}/{row['instance_count']},u={cm['mean_score']:.2f})")
        print(f"  {row['spec_id']:45s} (N={row['instance_count']:2d}): " + " | ".join(parts))

    print(f"Total tokens={report.total_usage.total_tokens:,} | Total cost=${report.total_usage.estimated_cost_usd:.4f}")
    return 0


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--mode", choices=["3way", "temp_control"], default="3way")
    p.add_argument("--run-id", required=True)
    p.add_argument("--concurrency", type=int, default=6)
    args = p.parse_args()
    return asyncio.run(_run(args.mode, args.run_id, args.concurrency))


if __name__ == "__main__":
    sys.exit(main())
