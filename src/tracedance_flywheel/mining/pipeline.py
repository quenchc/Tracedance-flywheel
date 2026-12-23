"""End-to-end M2 Mining Pipeline orchestrator.

Routes queries through:
1. Direct spec lookup (`--spec`) OR Repeated-Voting Catalog Matcher (`--query`)
2. Automatic fallback to Anchor Synthesis Loop on `no_match` (or `--force-synthesize`)
3. Trace constraint filtering + CPU AST-safe Anchor execution (single / AND / OR)
4. Fast-Model verbatim semantic confirmation over Condensed Trace Views
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable, Optional

from tracedance_flywheel.catalog.specs import (
    get_catalog_spec,
    get_catalog_specs,
    load_spec_by_id,
)
from tracedance_flywheel.llm_client import DeepSeekClient
from tracedance_flywheel.mining.anchor_runner import (
    compose_candidate_hits,
    filter_traces_by_constraints,
    run_anchor_on_traces,
)
from tracedance_flywheel.mining.catalog_matcher import match_query_to_catalog
from tracedance_flywheel.mining.confirm import confirm_candidates_batch
from tracedance_flywheel.mining.synthesis_loop import run_anchor_synthesis_loop
from tracedance_flywheel.schema import (
    BehaviorSpec,
    CandidateHit,
    MiningReport,
    SessionTrace,
    SynthesisIterationRecord,
    TokenUsage,
)


async def run_mining_pipeline(
    client: DeepSeekClient,
    *,
    traces: list[SessionTrace],
    query: Optional[str] = None,
    spec_id: Optional[str] = None,
    specs_dir: Optional[Path] = None,
    force_synthesize: bool = False,
    max_rounds: int = 5,
    min_confirmation_rate: float = 0.25,
    min_confirmed_hits: int = 3,
    sample_size: int = 12,
    max_confirm: Optional[int] = None,
    skip_confirm: bool = False,
    num_votes: int = 3,
    on_synthesis_round: Optional[Callable[[SynthesisIterationRecord], None]] = None,
) -> MiningReport:
    """Execute end-to-end TraceDance M2 behavior mining over a corpus of SessionTraces."""
    if not query and not spec_id:
        raise ValueError("Must provide either `query` or `spec_id`.")

    resolved_specs_dir = specs_dir or client.config.specs_dir
    total_usage = TokenUsage()
    traces_by_session = {tr.session_id: tr for tr in traces}

    # Mode A: Direct spec_id execution (catalog or saved synthesized spec)
    if spec_id and not force_synthesize:
        spec = load_spec_by_id(spec_id, specs_dir=resolved_specs_dir)
        hits, stats = run_anchor_on_traces(spec.anchor_code, traces, spec_id=spec.spec_id)
        confirmed = []
        if not skip_confirm and hits:
            confirmed, c_usage = await confirm_candidates_batch(
                client,
                specs_by_id={spec.spec_id: spec},
                traces_by_session=traces_by_session,
                candidates=hits,
                max_candidates=max_confirm,
            )
            total_usage = total_usage.add(c_usage)

        return MiningReport(
            query=query or f"spec:{spec.spec_id}",
            mode="direct_spec",
            composition="single",
            spec_ids=[spec.spec_id],
            specs=[spec],
            sessions_scanned=len(traces),
            sessions_after_constraints=len(traces),
            candidate_hits=hits,
            confirmed_events=confirmed,
            anchor_elapsed_ms=stats.elapsed_ms,
            total_usage=total_usage,
        )

    assert query is not None
    match_result = None
    selected_specs: list[BehaviorSpec] = []
    composition = "single"
    trace_constraints: dict = {}
    mode: str = "catalog"

    # Mode B: Natural language query -> CatalogMatcher (unless --force-synthesize)
    if not force_synthesize:
        match_result = await match_query_to_catalog(
            client,
            query,
            catalog_specs=get_catalog_specs(),
            num_votes=num_votes,
        )
        total_usage = total_usage.add(match_result.usage)

        if match_result.status == "rejected":
            return MiningReport(
                query=query,
                mode="rejected",
                rejection_reason=match_result.rejection_reason,
                sessions_scanned=len(traces),
                sessions_after_constraints=len(traces),
                match_result=match_result,
                total_usage=total_usage,
            )

        if match_result.status == "matched":
            mode = "catalog"
            composition = match_result.composition
            trace_constraints = dict(match_result.trace_constraints)
            selected_specs = [get_catalog_spec(sid) for sid in match_result.matched_spec_ids]

    # Mode C: Anchor Synthesis Loop (when catalog returned no_match or force_synthesize=True)
    synthesis_result = None
    if not selected_specs:
        mode = "synthesized"
        synthesis_result = await run_anchor_synthesis_loop(
            client,
            query=query,
            traces=traces,
            specs_dir=resolved_specs_dir,
            max_rounds=max_rounds,
            min_confirmation_rate=min_confirmation_rate,
            min_confirmed_hits=min_confirmed_hits,
            sample_size=sample_size,
            on_round_complete=on_synthesis_round,
        )
        total_usage = total_usage.add(synthesis_result.usage)
        if not synthesis_result.accepted or synthesis_result.spec is None:
            return MiningReport(
                query=query,
                mode="rejected",
                rejection_reason=synthesis_result.rejection_reason,
                sessions_scanned=len(traces),
                sessions_after_constraints=len(traces),
                match_result=match_result,
                synthesis_result=synthesis_result,
                total_usage=total_usage,
            )
        selected_specs = [synthesis_result.spec]
        composition = "single"

    # Filter traces by any matched trace constraints
    filtered_traces = filter_traces_by_constraints(traces, trace_constraints)
    filtered_by_session = {tr.session_id: tr for tr in filtered_traces}

    # Execute CPU anchors across all selected specs (0 tokens)
    hits_by_spec: dict[str, list[CandidateHit]] = {}
    anchor_elapsed_ms = 0
    for sp in selected_specs:
        sp_hits, sp_stats = run_anchor_on_traces(
            sp.anchor_code,
            filtered_traces,
            spec_id=sp.spec_id,
        )
        anchor_elapsed_ms += sp_stats.elapsed_ms
        hits_by_spec[sp.spec_id] = sp_hits

    combined_hits = compose_candidate_hits(hits_by_spec, composition=composition)  # type: ignore[arg-type]

    # Fast Model semantic confirmation over Condensed Trace Views
    confirmed_events = []
    if not skip_confirm and combined_hits:
        specs_by_id = {sp.spec_id: sp for sp in selected_specs}
        confirmed_events, c_usage = await confirm_candidates_batch(
            client,
            specs_by_id=specs_by_id,
            traces_by_session=filtered_by_session,
            candidates=combined_hits,
            max_candidates=max_confirm,
        )
        total_usage = total_usage.add(c_usage)

    return MiningReport(
        query=query,
        mode=mode,  # type: ignore[arg-type]
        composition=composition,  # type: ignore[arg-type]
        spec_ids=[sp.spec_id for sp in selected_specs],
        specs=selected_specs,
        trace_constraints=trace_constraints,
        sessions_scanned=len(traces),
        sessions_after_constraints=len(filtered_traces),
        candidate_hits=combined_hits,
        confirmed_events=confirmed_events,
        anchor_elapsed_ms=anchor_elapsed_ms,
        match_result=match_result,
        synthesis_result=synthesis_result,
        total_usage=total_usage,
    )


def save_mining_report(report: MiningReport, output_path: Path) -> Path:
    """Persist a MiningReport as JSON."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        json.dumps(report.model_dump(), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return output_path
