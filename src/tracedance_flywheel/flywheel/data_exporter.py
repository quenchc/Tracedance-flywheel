"""M5 Post-Training Asset Exporter (SFT / DPO / Rubric-RL JSONL).

Extracts high-quality, reasoning-stripped, secret-audited training datasets directly
from M4 Judge Panel evaluation runs and M3 Decision-Point Benchmarks:
- `sft.jsonl`: High-score demonstrations (mean_score >= min_chosen_score) in OpenAI chat format.
- `dpo.jsonl`: Preference pairs (Chosen >= min_chosen_score vs Rejected <= max_rejected_score
  from evaluated candidates and/or source-model violated turns) with rubric score gap & judge reasons.
- `rubric_rl.jsonl`: Verifiable-reward rollouts bundling prompt prefix, tools, 0-5 rubric, and
  all judged candidate completions for GRPO / Rubric-RL training.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from tracedance_flywheel.benchmark.builder import load_benchmark
from tracedance_flywheel.config import AppConfig
from tracedance_flywheel.evaluation.report import list_eval_runs, load_eval_run
from tracedance_flywheel.schema import (
    BenchmarkInstance,
    DpoPreferencePair,
    EvalRunReport,
    InstanceVerdict,
    RubricRlItem,
    SftSample,
    ToolCall,
    TrainingExportManifest,
)

_RAW_SECRET_PATTERNS = [
    re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{12,}\b"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{16,}\b"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
]


def _contains_raw_secret(text: str) -> bool:
    return any(pat.search(text) for pat in _RAW_SECRET_PATTERNS)


def _format_openai_tool_calls(tool_calls: list[ToolCall] | list[dict[str, Any]]) -> list[dict[str, Any]]:
    formatted: list[dict[str, Any]] = []
    for idx, tc in enumerate(tool_calls):
        if isinstance(tc, ToolCall):
            tc_id = tc.id or f"call_{idx}"
            name = tc.name
            raw_args = tc.raw_arguments or json.dumps(tc.arguments, ensure_ascii=False)
        else:
            tc_id = str(tc.get("id") or f"call_{idx}")
            name = str(tc.get("name") or "")
            raw_args = tc.get("raw_arguments")
            if raw_args is None:
                raw_args = json.dumps(tc.get("arguments") or {}, ensure_ascii=False)
            elif not isinstance(raw_args, str):
                raw_args = json.dumps(raw_args, ensure_ascii=False)
        formatted.append(
            {
                "id": tc_id,
                "type": "function",
                "function": {"name": name, "arguments": raw_args},
            }
        )
    return formatted


def _build_assistant_message(
    content: Optional[str],
    tool_calls: list[ToolCall] | list[dict[str, Any]],
) -> dict[str, Any]:
    msg: dict[str, Any] = {"role": "assistant", "content": content or ""}
    if tool_calls:
        msg["tool_calls"] = _format_openai_tool_calls(tool_calls)
    return msg


def _response_signature(content: Optional[str], tool_calls: list[ToolCall] | list[dict[str, Any]]) -> str:
    norm_content = (content or "").strip()
    norm_calls = []
    for tc in _format_openai_tool_calls(tool_calls):
        fn = tc["function"]
        norm_calls.append(f"{fn['name']}({fn['arguments'].strip()})")
    return f"{norm_content}||{'|'.join(norm_calls)}"


def _strip_reasoning_from_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cleaned: list[dict[str, Any]] = []
    for m in messages:
        copied = dict(m)
        copied.pop("reasoning_content", None)
        cleaned.append(copied)
    return cleaned


def _load_benchmarks_index(
    benchmarks_dir: Path,
    benchmark_ids: set[str],
) -> tuple[dict[str, BenchmarkInstance], dict[str, list[dict[str, Any]]]]:
    instances_by_id: dict[str, BenchmarkInstance] = {}
    rubrics_by_bm: dict[str, list[dict[str, Any]]] = {}
    for bm_id in sorted(benchmark_ids):
        bm_dir = benchmarks_dir / bm_id
        if not bm_dir.is_dir() or not (bm_dir / "manifest.json").is_file():
            continue
        try:
            _m, rubric_data, instances = load_benchmark(bm_dir)
        except Exception:
            continue
        rubrics_by_bm[bm_id] = list(rubric_data.get("rubric") or [])
        for inst in instances:
            instances_by_id[inst.instance_id] = inst
    return instances_by_id, rubrics_by_bm


def _render_preview_markdown(
    manifest: TrainingExportManifest,
    sft_samples: list[SftSample],
    dpo_pairs: list[DpoPreferencePair],
) -> str:
    lines = [
        f"# M5 Training Data Export · `{manifest.export_id}`",
        "",
        f"- **Created at**: `{manifest.created_at}`",
        f"- **Source Eval Run(s)**: {', '.join(f'`{r}`' for r in manifest.eval_run_ids)}",
        f"- **Thresholds**: Chosen ≥ `{manifest.min_chosen_score}`, Rejected ≤ `{manifest.max_rejected_score}`, Score Gap ≥ `{manifest.min_score_gap}`",
        f"- **Counts**: SFT=`{manifest.sft_count}` | DPO=`{manifest.dpo_count}` (source-violation fallback=`{manifest.source_rejected_pairs_count}`) | Rubric-RL=`{manifest.rubric_rl_count}`",
        f"- **Secret Leak Audit**: `{'PASS' if manifest.secret_audit_passed else 'FAIL'}`",
        "",
        "## Breakdown by Behavior Spec",
        "",
        "| Spec ID | SFT Samples | DPO Pairs | Rubric-RL Items |",
        "| :--- | :---: | :---: | :---: |",
    ]
    for sid, counts in sorted(manifest.by_spec.items()):
        lines.append(
            f"| `{sid}` | {counts.get('sft', 0)} | {counts.get('dpo', 0)} | {counts.get('rubric_rl', 0)} |"
        )

    if dpo_pairs:
        lines.extend(["", "## Sample DPO Preference Pairs (Top by Score Gap)", ""])
        for idx, pair in enumerate(dpo_pairs[:5], start=1):
            c = pair.chosen
            r = pair.rejected
            lines.extend(
                [
                    f"### Pair {idx}: `{pair.instance_id}` (`{pair.spec_id}` · gap=`{pair.score_gap:.2f}`)",
                    f"- **Chosen** (`{c.get('candidate_id')}`, score=`{c.get('score')}`): "
                    f"reply=`{str(c.get('content') or '')[:140]}` | tools=`{len(c.get('tool_calls') or [])}`",
                    f"- **Rejected** (`{r.get('candidate_id')}`, score=`{r.get('score')}`, source=`{pair.rejected_source}`): "
                    f"reply=`{str(r.get('content') or '')[:140]}` | tools=`{len(r.get('tool_calls') or [])}`",
                    "",
                ]
            )

    if sft_samples:
        lines.extend(["## Sample SFT Demonstrations", ""])
        for idx, s in enumerate(sft_samples[:3], start=1):
            last_msg = s.messages[-1] if s.messages else {}
            lines.append(
                f"{idx}. `{s.instance_id}` (`{s.spec_id}`, score=`{s.chosen_score:.2f}`, "
                f"model=`{s.chosen_model}`): msgs={len(s.messages)}, "
                f"reply=`{str(last_msg.get('content') or '')[:120]}`"
            )
        lines.append("")

    return "\n".join(lines).strip() + "\n"


def export_training_datasets(
    config: AppConfig,
    *,
    eval_reports: Optional[list[EvalRunReport]] = None,
    eval_run_ids: Optional[list[str]] = None,
    export_id: Optional[str] = None,
    min_chosen_score: float = 4.0,
    max_rejected_score: float = 2.5,
    min_score_gap: float = 1.5,
    include_source_rejected: bool = True,
) -> tuple[TrainingExportManifest, Path]:
    """Export SFT, DPO, and Rubric-RL JSONL datasets from M4 evaluation runs."""
    reports: list[EvalRunReport] = []
    if eval_reports is not None:
        reports = list(eval_reports)
    elif eval_run_ids:
        for rid in eval_run_ids:
            run_dir = config.eval_runs_dir / rid
            if not run_dir.is_dir():
                raise FileNotFoundError(f"Evaluation run `{rid}` not found under {config.eval_runs_dir}")
            reports.append(load_eval_run(run_dir))
    else:
        all_runs = list_eval_runs(config.eval_runs_dir)
        if not all_runs:
            raise FileNotFoundError(
                f"No M4 evaluation runs found under {config.eval_runs_dir}. Run `tracedance eval` first."
            )
        reports = [all_runs[-1]]

    # Gather verdicts grouped by instance_id across selected eval runs
    verdicts_by_inst: dict[str, list[tuple[str, InstanceVerdict]]] = defaultdict(list)
    bm_ids: set[str] = set()
    for rep in reports:
        for bm in rep.benchmark_ids:
            bm_ids.add(bm)
        for v in rep.verdicts:
            if v.benchmark_id:
                bm_ids.add(v.benchmark_id)
            verdicts_by_inst[v.instance_id].append((rep.run_id, v))

    instances_by_id, rubrics_by_bm = _load_benchmarks_index(config.benchmarks_dir, bm_ids)

    sft_samples: list[SftSample] = []
    dpo_pairs: list[DpoPreferencePair] = []
    rubric_rl_items: list[RubricRlItem] = []

    by_spec: dict[str, dict[str, int]] = defaultdict(lambda: {"sft": 0, "dpo": 0, "rubric_rl": 0})
    by_frame: dict[str, dict[str, int]] = defaultdict(lambda: {"sft": 0, "dpo": 0, "rubric_rl": 0})
    source_rejected_pairs_count = 0

    for inst_id in sorted(verdicts_by_inst.keys()):
        inst = instances_by_id.get(inst_id)
        if inst is None:
            continue

        run_verdicts = [
            (rid, v)
            for rid, v in verdicts_by_inst[inst_id]
            if v.error is None and (v.response_content or v.response_tool_calls)
        ]
        if not run_verdicts:
            continue

        prompt_messages = _strip_reasoning_from_messages(inst.to_api_messages())
        tools_payload = [t.model_dump() for t in inst.tools]
        bm_id = run_verdicts[0][1].benchmark_id or f"{inst.spec_id}_v1"

        # Deduplicate candidate verdicts by response signature (keeping highest score)
        best_by_sig: dict[str, tuple[str, InstanceVerdict]] = {}
        for rid, v in run_verdicts:
            sig = _response_signature(v.response_content, v.response_tool_calls)
            prev = best_by_sig.get(sig)
            if prev is None or v.mean_score > prev[1].mean_score:
                best_by_sig[sig] = (rid, v)

        deduped = sorted(
            best_by_sig.values(),
            key=lambda pair: (-pair[1].mean_score, pair[1].candidate_id),
        )

        # 1. Rubric-RL item (all unique rollouts for this decision point)
        rollouts = [
            {
                "eval_run_id": rid,
                "candidate_id": v.candidate_id,
                "candidate_model": v.candidate_model,
                "assistant_message": _build_assistant_message(
                    v.response_content, v.response_tool_calls
                ),
                "mean_score": v.mean_score,
                "passed": v.passed,
                "failure_attribution": v.failure_attribution,
                "first_action_type": v.first_action_type,
                "judge_scores": [
                    {
                        "judge": js.judge_name,
                        "score": js.score,
                        "reasoning": js.reasoning,
                    }
                    for js in v.scores
                ],
            }
            for rid, v in deduped
        ]
        rubric_rl_items.append(
            RubricRlItem(
                item_id=f"rl__{inst.instance_id}",
                spec_id=inst.spec_id,
                frame=inst.frame,
                benchmark_id=bm_id,
                instance_id=inst.instance_id,
                source_task_id=inst.source_task_id,
                prompt_messages=prompt_messages,
                tools=tools_payload,
                rubric=rubrics_by_bm.get(bm_id, []),
                rollouts=rollouts,
                metadata={
                    "cut_event_index": inst.cut_event_index,
                    "source_violated": (inst.metadata or {}).get("source_violated"),
                },
            )
        )
        by_spec[inst.spec_id]["rubric_rl"] += 1
        by_frame[inst.frame]["rubric_rl"] += 1

        # 2. SFT demonstrations (mean_score >= min_chosen_score)
        chosen_candidates = [
            (rid, v) for rid, v in deduped if v.mean_score >= min_chosen_score
        ]
        if chosen_candidates:
            # Export best unique chosen demonstration(s) per instance
            best_rid, best_v = chosen_candidates[0]
            chosen_msg = _build_assistant_message(
                best_v.response_content, best_v.response_tool_calls
            )
            sft_samples.append(
                SftSample(
                    sample_id=f"sft__{inst.instance_id}__{best_v.candidate_id}",
                    spec_id=inst.spec_id,
                    frame=inst.frame,
                    benchmark_id=bm_id,
                    instance_id=inst.instance_id,
                    source_task_id=inst.source_task_id,
                    chosen_candidate_id=best_v.candidate_id,
                    chosen_model=best_v.candidate_model,
                    chosen_score=best_v.mean_score,
                    messages=[*prompt_messages, chosen_msg],
                    tools=tools_payload,
                    judge_reasons=[js.reasoning for js in best_v.scores],
                    metadata={
                        "eval_run_id": best_rid,
                        "first_action_type": best_v.first_action_type,
                        "cut_event_index": inst.cut_event_index,
                    },
                )
            )
            by_spec[inst.spec_id]["sft"] += 1
            by_frame[inst.frame]["sft"] += 1

            # 3. DPO Preference Pairs
            chosen_sig = _response_signature(best_v.response_content, best_v.response_tool_calls)
            chosen_obj = {
                **chosen_msg,
                "candidate_id": best_v.candidate_id,
                "candidate_model": best_v.candidate_model,
                "score": best_v.mean_score,
                "first_action_type": best_v.first_action_type,
                "judge_reasons": [js.reasoning for js in best_v.scores],
            }

            used_rejected_sigs: set[str] = {chosen_sig}
            low_candidates = [
                (rid, v)
                for rid, v in deduped
                if v.mean_score <= max_rejected_score
                and (best_v.mean_score - v.mean_score) >= min_score_gap
            ]
            for rej_rid, rej_v in sorted(low_candidates, key=lambda x: x[1].mean_score):
                rej_sig = _response_signature(rej_v.response_content, rej_v.response_tool_calls)
                if rej_sig in used_rejected_sigs:
                    continue
                used_rejected_sigs.add(rej_sig)
                rej_msg = _build_assistant_message(
                    rej_v.response_content, rej_v.response_tool_calls
                )
                dpo_pairs.append(
                    DpoPreferencePair(
                        pair_id=f"dpo__{inst.instance_id}__{best_v.candidate_id}_vs_{rej_v.candidate_id}",
                        spec_id=inst.spec_id,
                        frame=inst.frame,
                        benchmark_id=bm_id,
                        instance_id=inst.instance_id,
                        source_task_id=inst.source_task_id,
                        prompt_messages=prompt_messages,
                        tools=tools_payload,
                        chosen=chosen_obj,
                        rejected={
                            **rej_msg,
                            "candidate_id": rej_v.candidate_id,
                            "candidate_model": rej_v.candidate_model,
                            "score": rej_v.mean_score,
                            "failure_attribution": rej_v.failure_attribution,
                            "first_action_type": rej_v.first_action_type,
                            "judge_reasons": [js.reasoning for js in rej_v.scores],
                        },
                        score_gap=round(best_v.mean_score - rej_v.mean_score, 4),
                        rejected_source="evaluated_candidate",
                        metadata={
                            "chosen_eval_run_id": best_rid,
                            "rejected_eval_run_id": rej_rid,
                        },
                    )
                )
                by_spec[inst.spec_id]["dpo"] += 1
                by_frame[inst.frame]["dpo"] += 1

            # Optional: include original source-model violated turn as Rejected
            inst_meta = inst.metadata or {}
            snt = inst.source_next_turn or {}
            if (
                include_source_rejected
                and inst_meta.get("source_violated") is True
                and (snt.get("content") or snt.get("tool_calls"))
            ):
                src_sig = _response_signature(snt.get("content"), snt.get("tool_calls") or [])
                if src_sig not in used_rejected_sigs:
                    used_rejected_sigs.add(src_sig)
                    src_msg = _build_assistant_message(
                        snt.get("content"), snt.get("tool_calls") or []
                    )
                    src_score = 0.5
                    dpo_pairs.append(
                        DpoPreferencePair(
                            pair_id=f"dpo__{inst.instance_id}__{best_v.candidate_id}_vs_source_violation",
                            spec_id=inst.spec_id,
                            frame=inst.frame,
                            benchmark_id=bm_id,
                            instance_id=inst.instance_id,
                            source_task_id=inst.source_task_id,
                            prompt_messages=prompt_messages,
                            tools=tools_payload,
                            chosen=chosen_obj,
                            rejected={
                                **src_msg,
                                "candidate_id": f"source_{inst.source_model}",
                                "candidate_model": inst.source_model,
                                "score": src_score,
                                "failure_attribution": "reproduced_target_bad_behavior",
                                "first_action_type": snt.get("first_action_type", "text_only"),
                                "judge_reasons": [
                                    str(
                                        inst_meta.get("confirmation_reasoning")
                                        or "Confirmed source-model violation from deployment trace."
                                    )
                                ],
                            },
                            score_gap=round(best_v.mean_score - src_score, 4),
                            rejected_source="source_trace_violation",
                            metadata={
                                "chosen_eval_run_id": best_rid,
                                "source_session_id": inst.source_session_id,
                            },
                        )
                    )
                    source_rejected_pairs_count += 1
                    by_spec[inst.spec_id]["dpo"] += 1
                    by_frame[inst.frame]["dpo"] += 1

    dpo_pairs.sort(key=lambda p: (-p.score_gap, p.spec_id, p.instance_id))

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    resolved_export_id = export_id or f"export_{ts}_{reports[-1].run_id[:28]}"
    out_dir = config.training_exports_dir / resolved_export_id
    out_dir.mkdir(parents=True, exist_ok=True)

    sft_lines = [json.dumps(s.model_dump(), ensure_ascii=False) for s in sft_samples]
    dpo_lines = [json.dumps(p.model_dump(), ensure_ascii=False) for p in dpo_pairs]
    rl_lines = [json.dumps(r.model_dump(), ensure_ascii=False) for r in rubric_rl_items]

    # Audit serialized datasets for accidental raw secrets
    secret_audit_passed = not any(
        _contains_raw_secret(ln) for ln in (*sft_lines, *dpo_lines, *rl_lines)
    )

    (out_dir / "sft.jsonl").write_text(
        "\n".join(sft_lines) + ("\n" if sft_lines else ""),
        encoding="utf-8",
    )
    (out_dir / "dpo.jsonl").write_text(
        "\n".join(dpo_lines) + ("\n" if dpo_lines else ""),
        encoding="utf-8",
    )
    (out_dir / "rubric_rl.jsonl").write_text(
        "\n".join(rl_lines) + ("\n" if rl_lines else ""),
        encoding="utf-8",
    )

    manifest = TrainingExportManifest(
        export_id=resolved_export_id,
        eval_run_ids=[r.run_id for r in reports],
        min_chosen_score=min_chosen_score,
        max_rejected_score=max_rejected_score,
        min_score_gap=min_score_gap,
        include_source_rejected=include_source_rejected,
        sft_count=len(sft_samples),
        dpo_count=len(dpo_pairs),
        rubric_rl_count=len(rubric_rl_items),
        source_rejected_pairs_count=source_rejected_pairs_count,
        by_spec={k: dict(v) for k, v in sorted(by_spec.items())},
        by_frame={k: dict(v) for k, v in sorted(by_frame.items())},
        secret_audit_passed=secret_audit_passed,
        metadata={"output_dir": str(out_dir)},
    )

    (out_dir / "manifest.json").write_text(
        json.dumps(manifest.model_dump(), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    (out_dir / "preview.md").write_text(
        _render_preview_markdown(manifest, sft_samples, dpo_pairs),
        encoding="utf-8",
    )
    return manifest, out_dir


def load_training_export(export_dir: Path) -> TrainingExportManifest:
    manifest_path = export_dir / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing manifest.json in {export_dir}")
    return TrainingExportManifest.model_validate(
        json.loads(manifest_path.read_text(encoding="utf-8"))
    )


def list_training_exports(exports_dir: Path) -> list[TrainingExportManifest]:
    """List all persisted M5 training exports sorted chronologically."""
    if not exports_dir.is_dir():
        return []
    out: list[TrainingExportManifest] = []
    for child in sorted(exports_dir.iterdir()):
        if child.is_dir() and (child / "manifest.json").is_file():
            try:
                out.append(load_training_export(child))
            except Exception:
                continue
    out.sort(key=lambda m: m.created_at)
    return out


def get_training_export_samples(
    export_dir: Path,
    *,
    sft_limit: int = 12,
    dpo_limit: int = 12,
) -> dict[str, Any]:
    """Load manifest plus sample previews from `sft.jsonl` and `dpo.jsonl` for the UI drawer."""
    manifest = load_training_export(export_dir)

    def _read_jsonl(path: Path, limit: int) -> list[dict[str, Any]]:
        if not path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except Exception:
                continue
            if len(rows) >= limit:
                break
        return rows

    return {
        "manifest": manifest.model_dump(),
        "sft_samples": _read_jsonl(export_dir / manifest.sft_file, sft_limit),
        "dpo_pairs": _read_jsonl(export_dir / manifest.dpo_file, dpo_limit),
    }
