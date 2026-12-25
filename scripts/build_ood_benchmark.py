"""Stage 3 builder: run existing M2 mining + M3 three-frame truncation pipeline
solely on data/traces/ood_v1_baseline to create suite_version=ood_v1 benchmarks.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

from tracedance_flywheel.agent.recorder import load_traces_dir
from tracedance_flywheel.benchmark.builder import build_benchmark_from_spec_or_query
from tracedance_flywheel.catalog.specs import get_catalog_specs, load_saved_specs
from tracedance_flywheel.config import load_config
from tracedance_flywheel.llm_client import DeepSeekClient
from tracedance_flywheel.schema import TokenUsage


async def _run() -> int:
    cfg = load_config()
    cfg.resolve_api_key(required=True)

    trace_dir = cfg.traces_dir / "ood_v1_baseline"
    traces = load_traces_dir(trace_dir)
    assert len(traces) == 8, f"Expected 8 ood_v1_baseline traces, got {len(traces)}"

    all_specs = [*get_catalog_specs(), *load_saved_specs(cfg.specs_dir)]
    total_usage = TokenUsage()
    summary = []

    async with DeepSeekClient(cfg) as client:
        for idx, sp in enumerate(all_specs, start=1):
            print(f"[{idx}/{len(all_specs)}] M2+M3 building {sp.spec_id} (suite=ood_v1)...", flush=True)
            manifest, _spec, instances, out_dir = await build_benchmark_from_spec_or_query(
                client,
                traces=traces,
                benchmarks_dir=cfg.benchmarks_dir,
                specs_dir=cfg.specs_dir,
                spec_id=sp.spec_id,
                source_trace_version="ood_v1_baseline",
                suite_version="ood_v1",
                skip_confirm=False,
                only_violated=False,
                allow_harness_forced=False,
            )
            total_usage = total_usage.add(manifest.build_usage)
            row = {
                "benchmark_id": manifest.benchmark_id,
                "spec_id": manifest.spec_id,
                "frame": manifest.frame,
                "spec_source": manifest.spec_source,
                "total_candidates": manifest.total_candidates,
                "confirmed_candidates": manifest.confirmed_candidates,
                "instance_count": manifest.instance_count,
                "unique_sessions": manifest.unique_sessions,
                "source_violated": manifest.source_violated_count,
                "source_compliant": manifest.source_compliant_count,
                "rejected_count": manifest.rejected_count,
                "harness_forced_filtered": manifest.harness_forced_filtered,
                "deduplicated_count": manifest.deduplicated_count,
                "reasoning_events_stripped": manifest.reasoning_events_stripped,
                "instance_ids": [i.instance_id for i in instances],
                "out_dir": str(out_dir),
            }
            summary.append(row)
            print(
                f"  -> {manifest.benchmark_id}: candidates={manifest.total_candidates}, "
                f"confirmed={manifest.confirmed_candidates}, instances={manifest.instance_count} "
                f"(violated={manifest.source_violated_count}, compliant={manifest.source_compliant_count}, "
                f"filtered={manifest.rejected_count})",
                flush=True,
            )

    total_inst = sum(r["instance_count"] for r in summary)
    out_summary = {
        "suite_version": "ood_v1",
        "source_trace_version": "ood_v1_baseline",
        "total_benchmarks": len(summary),
        "non_empty_benchmarks": [r["benchmark_id"] for r in summary if r["instance_count"] > 0],
        "total_instances": total_inst,
        "build_tokens": total_usage.total_tokens,
        "build_cost_usd": round(total_usage.estimated_cost_usd, 5),
        "benchmarks": summary,
    }
    summary_path = cfg.benchmarks_dir / "ood_v1_build_summary.json"
    summary_path.write_text(json.dumps(out_summary, indent=2, ensure_ascii=False), encoding="utf-8")

    print(
        f"\nBuilt {len(summary)} suites ({len(out_summary['non_empty_benchmarks'])} non-empty), "
        f"{total_inst} OOD decision-point instances. "
        f"Tokens={total_usage.total_tokens:,} (${total_usage.estimated_cost_usd:.5f})"
    )
    print(f"Summary saved to {summary_path}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_run()))
