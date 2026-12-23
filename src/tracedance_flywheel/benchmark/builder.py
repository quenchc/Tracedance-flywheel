"""M3 Versioned Benchmark Builder & Loader.

Packages validated decision-point instances into versioned directories under
`data/benchmarks/<benchmark_id>/`:
- `manifest.json`: BenchmarkManifest (counts, validity audit, rejection breakdown, cost)
- `instances.jsonl`: Reasoning-stripped BenchmarkInstance records (1 JSON per line)
- `rubric.json`: BehaviorSpec metadata, cut_contract, confirmation_criterion, 0-5 rubric
- `review.md` & `review.html`: Side-by-side human inspection views
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Optional

from tracedance_flywheel.benchmark.cutter import cut_decision_point
from tracedance_flywheel.benchmark.inspector import write_review_reports
from tracedance_flywheel.catalog.specs import load_spec_by_id
from tracedance_flywheel.llm_client import DeepSeekClient
from tracedance_flywheel.mining.pipeline import run_mining_pipeline
from tracedance_flywheel.schema import (
    BehaviorSpec,
    BenchmarkInstance,
    BenchmarkManifest,
    CandidateHit,
    ConfirmedEvent,
    CutRejection,
    MiningReport,
    SessionTrace,
    TokenUsage,
)


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", text.strip().lower()).strip("_")
    return slug[:64] or "benchmark"


def build_benchmark_from_mining_report(
    *,
    report: MiningReport,
    traces: list[SessionTrace],
    benchmarks_dir: Path,
    source_trace_version: str = "v1_baseline",
    suite_version: str = "v1",
    benchmark_id: Optional[str] = None,
    spec_id_filter: Optional[str] = None,
    only_confirmed: bool = True,
    only_violated: bool = False,
    allow_harness_forced: bool = False,
    max_per_session: Optional[int] = None,
    mining_report_source: Optional[str] = None,
    on_instance_progress: Optional[Callable[[int, int, str], None]] = None,
) -> tuple[BenchmarkManifest, BehaviorSpec, list[BenchmarkInstance], Path]:
    """Build and persist one versioned Benchmark directory from a `MiningReport` + traces."""
    if not report.specs:
        raise ValueError("MiningReport has no BehaviorSpec (e.g. rejected query).")

    spec: Optional[BehaviorSpec] = None
    if spec_id_filter:
        spec = next((s for s in report.specs if s.spec_id == spec_id_filter), None)
        if spec is None:
            raise KeyError(f"Spec {spec_id_filter!r} not present in MiningReport ({report.spec_ids}).")
    else:
        spec = report.specs[0]

    traces_by_session = {tr.session_id: tr for tr in traces}
    candidates_by_key: dict[tuple[str, int, str], CandidateHit] = {
        (h.session_id, h.event_index, h.spec_id): h for h in report.candidate_hits
    }

    # Determine which candidate points to cut
    items_to_cut: list[tuple[str, int, Optional[ConfirmedEvent], Optional[CandidateHit]]] = []
    confirmed_for_spec = [c for c in report.confirmed_events if c.spec_id == spec.spec_id]

    if only_confirmed and confirmed_for_spec:
        for ev in confirmed_for_spec:
            if not ev.confirmed:
                continue
            if only_violated and ev.source_violated is not True:
                continue
            cand = candidates_by_key.get((ev.session_id, ev.event_index, ev.spec_id))
            items_to_cut.append((ev.session_id, ev.event_index, ev, cand))
    else:
        # Fallback when mining ran with skip_confirm=True (CPU anchors only)
        for h in report.candidate_hits:
            if h.spec_id != spec.spec_id:
                continue
            items_to_cut.append((h.session_id, h.event_index, None, h))

    instances: list[BenchmarkInstance] = []
    rejected: list[CutRejection] = []
    seen_cut_keys: set[tuple[str, int]] = set()
    per_session_counts: Counter[str] = Counter()
    deduplicated_count = 0
    harness_forced_filtered = 0
    reasoning_events_stripped = 0

    total_items = len(items_to_cut)
    for idx, (session_id, focus_idx, conf, cand) in enumerate(items_to_cut, start=1):
        tr = traces_by_session.get(session_id)
        if tr is None:
            rejected.append(
                CutRejection(
                    session_id=session_id,
                    task_id=conf.task_id if conf else (cand.task_id if cand else "unknown"),
                    spec_id=spec.spec_id,
                    focus_event_index=focus_idx,
                    reason_code="trace_not_found",
                    reason_detail=f"Session {session_id} not found in loaded trace corpus",
                )
            )
            continue

        outcome = cut_decision_point(
            trace=tr,
            spec=spec,
            focus_event_index=focus_idx,
            confirmation=conf,
            candidate=cand,
            allow_harness_forced=allow_harness_forced,
        )

        if outcome.rejection is not None:
            rejected.append(outcome.rejection)
            if outcome.rejection.reason_code == "harness_forced_turn":
                harness_forced_filtered += 1
            if on_instance_progress:
                on_instance_progress(
                    idx,
                    total_items,
                    f"Filtered {tr.task_id}#{focus_idx} ({outcome.rejection.reason_code})",
                )
            continue

        assert outcome.instance is not None
        inst = outcome.instance
        dedup_key = (inst.source_session_id, inst.cut_event_index)
        if dedup_key in seen_cut_keys:
            deduplicated_count += 1
            rejected.append(
                CutRejection(
                    session_id=inst.source_session_id,
                    task_id=inst.source_task_id,
                    spec_id=spec.spec_id,
                    focus_event_index=focus_idx,
                    cut_event_index=inst.cut_event_index,
                    reason_code="duplicate_cut_point",
                    reason_detail=f"Resolved to identical cut_event_index=#{inst.cut_event_index} as an earlier hit",
                )
            )
            continue

        if max_per_session is not None and per_session_counts[inst.source_session_id] >= max_per_session:
            rejected.append(
                CutRejection(
                    session_id=inst.source_session_id,
                    task_id=inst.source_task_id,
                    spec_id=spec.spec_id,
                    focus_event_index=focus_idx,
                    cut_event_index=inst.cut_event_index,
                    reason_code="max_per_session_cap",
                    reason_detail=f"Exceeded max_per_session={max_per_session} cap for session",
                )
            )
            continue

        seen_cut_keys.add(dedup_key)
        per_session_counts[inst.source_session_id] += 1
        reasoning_events_stripped += int(inst.metadata.get("reasoning_events_stripped", 0))
        instances.append(inst)

        if on_instance_progress:
            on_instance_progress(
                idx,
                total_items,
                f"Cut {inst.instance_id} (prefix={len(inst.prefix_messages)} msgs)",
            )

    # Sort deterministically by (task_id, cut_event_index)
    instances.sort(key=lambda x: (x.source_task_id, x.cut_event_index, x.source_session_id))

    # Ensure unique instance_ids even if two sessions shared the same task_id & cut_event_index
    id_counts: Counter[str] = Counter()
    for inst in instances:
        base_id = inst.instance_id
        id_counts[base_id] += 1
        if id_counts[base_id] > 1:
            inst.instance_id = f"{base_id}_{id_counts[base_id]}"

    resolved_bm_id = benchmark_id or f"{_slugify(spec.spec_id)}_{_slugify(suite_version)}"
    out_dir = benchmarks_dir / resolved_bm_id
    out_dir.mkdir(parents=True, exist_ok=True)

    rejection_breakdown = dict(Counter(r.reason_code for r in rejected))
    viol_count = sum(1 for i in instances if i.metadata.get("source_violated") is True)
    comp_count = sum(1 for i in instances if i.metadata.get("source_violated") is False)
    unk_count = len(instances) - viol_count - comp_count

    manifest = BenchmarkManifest(
        benchmark_id=resolved_bm_id,
        suite_version=suite_version,
        spec_id=spec.spec_id,
        spec_name=spec.name,
        frame=spec.frame,
        spec_source=spec.source,
        source_trace_version=source_trace_version,
        cut_contract=spec.cut_contract,
        description=spec.description,
        sessions_scanned=report.sessions_scanned or len(traces),
        total_candidates=sum(1 for h in report.candidate_hits if h.spec_id == spec.spec_id),
        confirmed_candidates=sum(1 for c in confirmed_for_spec if c.confirmed),
        instance_count=len(instances),
        unique_sessions=len({i.source_session_id for i in instances}),
        source_violated_count=viol_count,
        source_compliant_count=comp_count,
        source_unknown_count=unk_count,
        rejected_count=len(rejected),
        deduplicated_count=deduplicated_count,
        harness_forced_filtered=harness_forced_filtered,
        reasoning_events_stripped=reasoning_events_stripped,
        rejection_breakdown=rejection_breakdown,
        rejected_candidates=rejected,
        mining_mode=report.mode,
        mining_query=report.query,
        mining_report_source=mining_report_source,
        build_usage=report.total_usage,
        metadata={
            "only_confirmed": only_confirmed,
            "only_violated": only_violated,
            "allow_harness_forced": allow_harness_forced,
            "max_per_session": max_per_session,
        },
    )

    # 1. Write instances.jsonl
    instances_path = out_dir / manifest.instances_file
    with instances_path.open("w", encoding="utf-8") as fh:
        for inst in instances:
            fh.write(json.dumps(inst.model_dump(), ensure_ascii=False) + "\n")

    # 2. Write rubric.json (full BehaviorSpec grading contract without bloating anchor_code if desired, keep full spec)
    rubric_payload = {
        "benchmark_id": manifest.benchmark_id,
        "spec_id": spec.spec_id,
        "name": spec.name,
        "frame": spec.frame,
        "source": spec.source,
        "description": spec.description,
        "cut_contract": spec.cut_contract,
        "confirmation_criterion": spec.confirmation_criterion,
        "pass_threshold": 4.0,
        "rubric": [lv.model_dump() for lv in spec.rubric],
        "metadata": spec.metadata,
    }
    (out_dir / manifest.rubric_file).write_text(
        json.dumps(rubric_payload, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    # 3. Write manifest.json
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest.model_dump(), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    # 4. Write human-readable review.md & review.html
    write_review_reports(out_dir, manifest, spec, instances)

    return manifest, spec, instances, out_dir


async def build_benchmark_from_spec_or_query(
    client: DeepSeekClient,
    *,
    traces: list[SessionTrace],
    benchmarks_dir: Path,
    specs_dir: Optional[Path] = None,
    spec_id: Optional[str] = None,
    query: Optional[str] = None,
    source_trace_version: str = "v1_baseline",
    suite_version: str = "v1",
    benchmark_id: Optional[str] = None,
    skip_confirm: bool = False,
    only_violated: bool = False,
    allow_harness_forced: bool = False,
    max_per_session: Optional[int] = None,
    max_confirm: Optional[int] = None,
    on_instance_progress: Optional[Callable[[int, int, str], None]] = None,
) -> tuple[BenchmarkManifest, BehaviorSpec, list[BenchmarkInstance], Path]:
    """Run M2 mining (direct spec or NL query) and immediately package the M3 Benchmark."""
    report = await run_mining_pipeline(
        client,
        traces=traces,
        query=query,
        spec_id=spec_id,
        specs_dir=specs_dir,
        skip_confirm=skip_confirm,
        max_confirm=max_confirm,
    )
    if report.mode == "rejected" or not report.specs:
        raise ValueError(
            f"Cannot build benchmark — mining rejected query: {report.rejection_reason}"
        )
    return build_benchmark_from_mining_report(
        report=report,
        traces=traces,
        benchmarks_dir=benchmarks_dir,
        source_trace_version=source_trace_version,
        suite_version=suite_version,
        benchmark_id=benchmark_id,
        spec_id_filter=spec_id if spec_id and spec_id in report.spec_ids else None,
        only_confirmed=not skip_confirm,
        only_violated=only_violated,
        allow_harness_forced=allow_harness_forced,
        max_per_session=max_per_session,
        on_instance_progress=on_instance_progress,
    )


def load_benchmark(
    benchmark_dir: Path,
) -> tuple[BenchmarkManifest, dict[str, Any], list[BenchmarkInstance]]:
    """Load `(manifest, rubric_dict, instances)` from a versioned benchmark directory."""
    manifest_path = benchmark_dir / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing manifest.json in {benchmark_dir}")

    manifest = BenchmarkManifest.model_validate(
        json.loads(manifest_path.read_text(encoding="utf-8"))
    )
    rubric_path = benchmark_dir / manifest.rubric_file
    rubric_data: dict[str, Any] = (
        json.loads(rubric_path.read_text(encoding="utf-8"))
        if rubric_path.is_file()
        else {}
    )

    instances: list[BenchmarkInstance] = []
    instances_path = benchmark_dir / manifest.instances_file
    if instances_path.is_file():
        for raw_line in instances_path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line:
                continue
            instances.append(BenchmarkInstance.model_validate(json.loads(line)))

    return manifest, rubric_data, instances


def list_benchmarks(benchmarks_dir: Path) -> list[BenchmarkManifest]:
    """List all valid versioned BenchmarkManifests under `data/benchmarks/`."""
    if not benchmarks_dir.is_dir():
        return []
    manifests: list[BenchmarkManifest] = []
    for child in sorted(benchmarks_dir.iterdir()):
        if child.is_dir() and (child / "manifest.json").is_file():
            try:
                manifest = BenchmarkManifest.model_validate(
                    json.loads((child / "manifest.json").read_text(encoding="utf-8"))
                )
                manifests.append(manifest)
            except Exception:
                continue
    return manifests


def resolve_spec_for_benchmark(
    rubric_data: dict[str, Any],
    specs_dir: Optional[Path] = None,
) -> Optional[BehaviorSpec]:
    """Best-effort resolve full BehaviorSpec from catalog/saved specs for a loaded benchmark."""
    spec_id = rubric_data.get("spec_id")
    if not spec_id:
        return None
    try:
        return load_spec_by_id(str(spec_id), specs_dir=specs_dir)
    except KeyError:
        return None
