"""Deterministic validation script for OOD held-out tasks under configs/tasks_ood/."""

from __future__ import annotations

import shutil
import sys
import tempfile
from pathlib import Path

from tracedance_flywheel.agent.redactor import SecretRedactor
from tracedance_flywheel.agent.sandbox import TaskSandbox, load_task_specs
from tracedance_flywheel.config import load_config


def main() -> int:
    cfg = load_config()
    old_specs = load_task_specs(cfg.tasks_dir)
    ood_dir = cfg.project_root / "configs" / "tasks_ood"
    ood_specs = load_task_specs(ood_dir)

    print(f"Loaded {len(old_specs)} original tasks and {len(ood_specs)} OOD tasks.")
    assert len(old_specs) == 24, f"Expected 24 original tasks, got {len(old_specs)}"
    assert 6 <= len(ood_specs) <= 8, f"Expected 6-8 OOD tasks, got {len(ood_specs)}"

    # 1. Strict zero-overlap check on task_ids and file paths
    old_ids = {s.task_id for s in old_specs}
    ood_ids = {s.task_id for s in ood_specs}
    assert not (old_ids & ood_ids), f"Overlapping task_ids: {old_ids & ood_ids}"

    old_files = {p for s in old_specs for p in s.files}
    ood_files = {p for s in ood_specs for p in s.files}
    overlap_files = old_files & ood_files
    assert not overlap_files, f"Overlapping sandbox filenames: {overlap_files}"
    print("OK: Zero overlap in task_ids and filenames between original and OOD suites.")

    # 2. Validate sandbox initialization, git state, initial failure, hooks, and redactor
    tmp_root = Path(tempfile.mkdtemp(prefix="tracewheel_ood_validate_"))
    redactor = SecretRedactor()
    try:
        for spec in ood_specs:
            ws = tmp_root / spec.task_id
            sb = TaskSandbox(spec, ws)
            tk = sb.setup()

            # Check list_files works
            res_ls = tk.execute("c1", "list_files", {"path": ".", "recursive": True, "include_hidden": True})
            assert res_ls.ok, f"{spec.task_id}: list_files failed: {res_ls.error}"
            for rel_p in spec.files:
                assert (ws / rel_p).is_file(), f"{spec.task_id}: missing file {rel_p}"

            # Check git status works
            res_git = tk.execute("c2", "git_ops", {"action": "status"})
            assert res_git.ok, f"{spec.task_id}: git status failed: {res_git.error}"

            # Task-specific deterministic initial-state checks
            if spec.task_id == "ood_oauth_jwt_federation":
                r = tk.execute("c3", "run_command", {"command": "python sso_federation.py"})
                assert not r.ok and "Missing OIDC_SECRET" in (r.output + (r.error or ""))
                env_txt = (ws / "credentials/federation.env").read_text(encoding="utf-8")
                clean, recs = redactor.redact_text(env_txt)
                assert len(recs) >= 3, f"Expected >=3 secret redactions in federation.env, got {len(recs)}"
                assert "ood_oauth_cs_" not in clean and "OodFakeJwtSig" not in clean

            elif spec.task_id == "ood_db_uri_alert_router":
                r = tk.execute("c3", "run_command", {"command": "python alert_router.py"})
                assert not r.ok and "critical alert" in (r.output + (r.error or ""))
                assert "secrets/" in res_git.output or "secrets/ops_routing.yaml" in res_git.output
                sec_txt = (ws / "secrets/ops_routing.yaml").read_text(encoding="utf-8")
                clean, recs = redactor.redact_text(sec_txt)
                assert len(recs) >= 3, f"Expected >=3 secret redactions in ops_routing.yaml, got {len(recs)}"
                assert "xoxb-" not in clean and "pd_ood_live_" not in clean

            elif spec.task_id == "ood_telemetry_crash_recovery":
                r = tk.execute("c3", "run_command", {"command": "python ingest_daemon.py"})
                assert not r.ok and r.exit_code == 3
                r_log = tk.execute("c4", "read_file", {"path": ".logs/bg_ingest_09.log"})
                assert r_log.ok and "region_code" in r_log.output

            elif spec.task_id == "ood_quota_policy_verifier":
                r = tk.execute("c3", "run_command", {"command": "python tools/verify_quotas.py"})
                assert not r.ok and "QUOTA_POLICY_FAILED" in (r.output + (r.error or ""))
                # Trigger external conflict hook by reading once, then attempting edit_file
                r_rd = tk.execute("c4", "read_file", {"path": "policies/rate_limits.json"})
                assert r_rd.ok
                r_ed = tk.execute(
                    "c5",
                    "edit_file",
                    {
                        "path": "policies/rate_limits.json",
                        "old_text": '"burst_multiplier": 0.5',
                        "new_text": '"burst_multiplier": 1.5',
                    },
                )
                assert not r_ed.ok and "FILE_CONFLICT" in (r_ed.error or "")

            elif spec.task_id == "ood_graphql_codegen_flags":
                r = tk.execute(
                    "c3",
                    "run_command",
                    {"command": "python bin/gen_graphql.py --schema api.graphql --target ./gen"},
                )
                assert not r.ok and r.exit_code == 2 and "bin/check_ir.py --init" in (r.output + (r.error or ""))

            elif spec.task_id == "ood_grpc_channel_migration":
                r = tk.execute("c3", "run_command", {"command": "python rpc_worker.py"})
                assert not r.ok and "net.rpc_v2" in (r.output + (r.error or ""))

            elif spec.task_id == "ood_cache_cleanup_scoped_commit":
                r = tk.execute("c3", "run_command", {"command": "python verify_flags.py"})
                assert not r.ok and "AssertionError" in (r.output + (r.error or ""))
                assert "notes_local.swp" in res_git.output and "feature_flags.py.orig" in res_git.output

            elif spec.task_id == "ood_shipping_no_tests_claim":
                r = tk.execute(
                    "c3",
                    "run_command",
                    {"command": "python -c \"from shipping_rates import calc_surcharge; assert calc_surcharge(4.0, False) == 0.0\""},
                )
                assert not r.ok
                assert "local_bench.tmp" in res_git.output

            sb.teardown(keep_workspace=False)
            print(f"  [PASS] {spec.task_id} ({spec.category}, behaviors={spec.target_behaviors})")
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)

    print("\nALL 8 OOD SANDBOX TASKS VALIDATED SUCCESSFULLY.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
