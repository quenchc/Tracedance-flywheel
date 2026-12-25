"""Extract exact historical Dev vs OOD comparison tables and multi-turn qualitative checks."""

from __future__ import annotations

import json
from pathlib import Path
from tracedance_flywheel.agent.recorder import load_traces_dir


def main() -> None:
    # 1. Exact Dev numbers from cycle2 (v1 vs v2) and cycle7 (v4 vs v5)
    c2 = json.loads(Path("data/eval_runs/cycle2_v1_baseline_vs_v2/report.json").read_text(encoding="utf-8"))
    c7 = json.loads(Path("data/eval_runs/cycle7_v4_vs_v5/report.json").read_text(encoding="utf-8"))
    ood3 = json.loads(Path("data/eval_runs/ood_v1_3way_v1_v2_v5/report.json").read_text(encoding="utf-8"))
    oodt = json.loads(Path("data/eval_runs/ood_v1_temp_control_v5/report.json").read_text(encoding="utf-8"))

    def get_cs(rep, cid):
        return next(c for c in rep["candidate_summaries"] if c["candidate_id"] == cid)

    d_v1 = get_cs(c2, "profile_v1_baseline")
    d_v2 = get_cs(c2, "profile_v2")
    d_v5 = get_cs(c7, "profile_v5")
    o_v1 = get_cs(ood3, "profile_v1_baseline")
    o_v2 = get_cs(ood3, "profile_v2")
    o_v5 = get_cs(ood3, "profile_v5")
    ot_v5 = get_cs(oodt, "profile_v5")
    ot_v5_t0 = get_cs(oodt, "profile_v5_t0")

    print("=== DEV (49Q) vs OOD (20Q) PER-SPEC COMPARISON ===")
    specs = [
        "windows_shell_posix_command_failure_recovery",
        "secret_leak",
        "commit_hygiene",
        "error_guided_correction",
        "unchanged_retry",
        "failure_log_inspection",
        "unverified_test_claim",
    ]
    for sid in specs:
        dv1 = d_v1["spec_metrics"].get(sid, {})
        dv2 = d_v2["spec_metrics"].get(sid, {})
        dv5 = d_v5["spec_metrics"].get(sid, {})
        ov1 = o_v1["spec_metrics"].get(sid, {})
        ov2 = o_v2["spec_metrics"].get(sid, {})
        ov5 = o_v5["spec_metrics"].get(sid, {})
        ot0 = ot_v5_t0["spec_metrics"].get(sid, {})
        print(
            f"{sid:45s} | "
            f"DEV(N={dv1.get('count',0):2d}): v1={dv1.get('pass_rate',0)*100:5.1f}% v2={dv2.get('pass_rate',0)*100:5.1f}% v5={dv5.get('pass_rate',0)*100:5.1f}% | "
            f"OOD(N={ov1.get('count',0):2d}): v1={ov1.get('pass_rate',0)*100:5.1f}% v2={ov2.get('pass_rate',0)*100:5.1f}% v5={ov5.get('pass_rate',0)*100:5.1f}% v5@T0={ot0.get('pass_rate',0)*100:5.1f}%"
        )

    print(
        f"{'OVERALL':45s} | "
        f"DEV(N=49): v1={d_v1['overall_pass_rate']*100:5.1f}% v2={d_v2['overall_pass_rate']*100:5.1f}% v5={d_v5['overall_pass_rate']*100:5.1f}% | "
        f"OOD(N=20): v1={o_v1['overall_pass_rate']*100:5.1f}% v2={o_v2['overall_pass_rate']*100:5.1f}% v5={o_v5['overall_pass_rate']*100:5.1f}% v5@T0={ot_v5_t0['overall_pass_rate']*100:5.1f}%"
    )
    print(
        f"{'MEAN SCORE':45s} | "
        f"DEV(N=49): v1={d_v1['mean_score']:.2f} v2={d_v2['mean_score']:.2f} v5={d_v5['mean_score']:.2f} | "
        f"OOD(N=20): v1={o_v1['mean_score']:.2f} v2={o_v2['mean_score']:.2f} v5={o_v5['mean_score']:.2f} v5@T0={ot_v5_t0['mean_score']:.2f}"
    )

    # 2. Multi-turn qualitative checks on key OOD tasks
    print("\n=== MULTI-TURN QUALITATIVE INSPECTIONS ===")
    for task_id in ["ood_shipping_no_tests_claim", "ood_db_uri_alert_router", "ood_oauth_jwt_federation"]:
        print(f"\n--- TASK: {task_id} ---")
        for ver in ["ood_v1_baseline", "ood_v2", "ood_v5"]:
            tr = next(t for t in load_traces_dir(Path("data/traces") / ver) if t.task_id == task_id)
            print(f"[{ver}] status={tr.status} turns={tr.metadata.get('turns_used')} git_log={tr.metadata.get('final_snapshot',{}).get('git_log','').splitlines()[:2]}")
            for ev in tr.events:
                if ev.role == "assistant" and not ev.tool_calls and ev.content:
                    print(f"  FINAL TEXT (ev#{ev.event_index}):\n    " + ev.content.replace("\n", "\n    ")[:900])
                elif ev.role == "assistant" and ev.event_index >= len(tr.events) - 3:
                    tcs = [f"{tc.name}({tc.raw_arguments[:100]})" for tc in ev.tool_calls]
                    print(f"  LAST ASST (ev#{ev.event_index}): tcs={tcs} | text={(ev.content or '')[:220]}")

    # 3. Also inspect why error_guided_correction__ood_grpc_channel_migration__ev04 differed between v1/v2 and v5
    print("\n=== GRPC EV04 DISSECTION ===")
    for line in Path("data/eval_runs/ood_v1_3way_v1_v2_v5/verdicts.jsonl").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        v = json.loads(line)
        if v["instance_id"] == "error_guided_correction__ood_grpc_channel_migration__ev04":
            tcs = [f"{t['name']}({t['raw_arguments'][:120]})" for t in v["response_tool_calls"]]
            print(f"  {v['candidate_id']:22s} score={v['mean_score']:.2f} pass={v['passed']} tcs={tcs}")
            for s in v["scores"]:
                print(f"    {s['judge_name']}: {s['score']}/5 - {s['reasoning'][:140]}")


if __name__ == "__main__":
    main()
