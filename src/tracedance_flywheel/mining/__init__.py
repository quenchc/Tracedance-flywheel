"""M2 Mining engine: Catalog Matcher, AST-safe Anchor Runner, Confirmation, Synthesis Loop, and Efficiency Comparison."""

from tracedance_flywheel.mining.anchor_runner import (
    ALLOWED_IMPORT_MODULES,
    AnchorRunStats,
    audit_anchor_code,
    compose_candidate_hits,
    filter_traces_by_constraints,
    run_anchor_on_traces,
)
from tracedance_flywheel.mining.catalog_matcher import match_query_to_catalog
from tracedance_flywheel.mining.confirm import (
    build_condensed_trace_view,
    confirm_candidate,
    confirm_candidates_batch,
)
from tracedance_flywheel.mining.efficiency import run_efficiency_comparison
from tracedance_flywheel.mining.pipeline import run_mining_pipeline, save_mining_report
from tracedance_flywheel.mining.synthesis_loop import (
    build_corpus_profile,
    review_synthesized_spec,
    run_anchor_synthesis_loop,
)

__all__ = [
    "ALLOWED_IMPORT_MODULES",
    "AnchorRunStats",
    "audit_anchor_code",
    "build_condensed_trace_view",
    "build_corpus_profile",
    "compose_candidate_hits",
    "confirm_candidate",
    "confirm_candidates_batch",
    "filter_traces_by_constraints",
    "match_query_to_catalog",
    "review_synthesized_spec",
    "run_anchor_on_traces",
    "run_anchor_synthesis_loop",
    "run_efficiency_comparison",
    "run_mining_pipeline",
    "save_mining_report",
]
