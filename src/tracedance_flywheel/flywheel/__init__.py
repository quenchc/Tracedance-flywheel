"""M5 Closed-Loop Flywheel package: targeted improvement, training exports, regression gate, and multi-cycle orchestration."""

from tracedance_flywheel.flywheel.data_exporter import (
    export_training_datasets,
    get_training_export_samples,
    list_training_exports,
    load_training_export,
)
from tracedance_flywheel.flywheel.improver import (
    generate_improvement_proposal,
    infer_next_version_name,
    list_proposals,
    load_proposal,
    select_improvement_targets,
)
from tracedance_flywheel.flywheel.orchestrator import run_flywheel_cycle
from tracedance_flywheel.flywheel.regression import (
    evaluate_regression_gate_from_report,
    list_gate_reports,
    load_gate_report,
    render_gate_markdown,
    run_regression_gate,
)

__all__ = [
    "evaluate_regression_gate_from_report",
    "export_training_datasets",
    "generate_improvement_proposal",
    "get_training_export_samples",
    "infer_next_version_name",
    "list_gate_reports",
    "list_proposals",
    "list_training_exports",
    "load_gate_report",
    "load_proposal",
    "load_training_export",
    "render_gate_markdown",
    "run_flywheel_cycle",
    "run_regression_gate",
    "select_improvement_targets",
]
