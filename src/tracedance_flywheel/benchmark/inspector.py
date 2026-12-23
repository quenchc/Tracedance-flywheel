"""Human-readable Markdown and HTML review report generator for M3 Benchmarks.

Side-by-side comparison of:
- Left / Section A: Truncated Decision-Point Continuation Prompt (reasoning stripped,
  zero post-cut leakage, preserved system prompt & tools, 0-5 Rubric).
- Right / Section B: Original Source Model Failure / Action Turn (what the source
  agent actually did at the cut point, violation tag, and Fast-Model verbatim evidence).
"""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from tracedance_flywheel.schema import (
    BehaviorSpec,
    BenchmarkInstance,
    BenchmarkManifest,
)


def _clip(text: str, limit: int = 900) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n... [truncated {len(text) - limit} chars]"


def _format_msg_md(idx: int, msg: dict[str, Any]) -> str:
    role = msg.get("role", "unknown")
    lines = [f"- **Msg #{idx} (`{role}`)**"]
    content = (msg.get("content") or "").strip()
    if role == "tool":
        tc_id = msg.get("tool_call_id", "")
        try:
            parsed = json.loads(content)
            status = "OK" if parsed.get("ok") else f"ERR (exit={parsed.get('exit_code')})"
            body = parsed.get("output") if parsed.get("ok") else (parsed.get("error") or parsed.get("output") or "")
            lines.append(f"  - tool_call_id: `{tc_id}` | status: **{status}**")
            if body:
                lines.append("  ```text\n  " + _clip(str(body), 500).replace("\n", "\n  ") + "\n  ```")
        except Exception:
            lines.append("  ```text\n  " + _clip(content, 500).replace("\n", "\n  ") + "\n  ```")
    else:
        if content:
            lines.append("  ```text\n  " + _clip(content, 600).replace("\n", "\n  ") + "\n  ```")
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            lines.append(
                f"  - `tool_call`: **{fn.get('name', '?')}**(`{_clip(str(fn.get('arguments', '')), 260)}`)"
            )
    return "\n".join(lines)


def render_benchmark_markdown(
    manifest: BenchmarkManifest,
    spec: BehaviorSpec,
    instances: list[BenchmarkInstance],
) -> str:
    """Render a complete human-readable Markdown review report for one Benchmark."""
    lines: list[str] = [
        f"# Benchmark Review Report: `{manifest.benchmark_id}`",
        "",
        f"- **Behavior Spec**: `{spec.spec_id}` — {spec.name} (`frame={spec.frame}`, `source={spec.source}`)",
        f"- **Source Trace Corpus**: `{manifest.source_trace_version}` ({manifest.sessions_scanned} sessions scanned)",
        f"- **Created At**: `{manifest.created_at}`",
        f"- **Instances Built**: **{manifest.instance_count}** across **{manifest.unique_sessions}** unique session(s)",
        f"  - Source Violated: `{manifest.source_violated_count}` | Source Compliant: `{manifest.source_compliant_count}` | Unlabelled: `{manifest.source_unknown_count}`",
        f"  - Filtered / Rejected: `{manifest.rejected_count}` (harness-forced: `{manifest.harness_forced_filtered}`, deduplicated: `{manifest.deduplicated_count}`)",
        f"  - Source `reasoning_content` turns stripped: `{manifest.reasoning_events_stripped}`",
        f"- **Build Token Cost**: `{manifest.build_usage.total_tokens:,}` tokens (`${manifest.build_usage.estimated_cost_usd:.5f}`)",
        "",
        "## 1. Cut Contract & Grading Rubric (0–5)",
        "",
        f"> **Cut Contract ({spec.frame.title()} Frame)**: {spec.cut_contract}",
        "",
        "| Score | Band | Description |",
        "| :---: | :--- | :--- |",
    ]
    for lv in sorted(spec.rubric, key=lambda r: r.score):
        lines.append(f"| **{lv.score}** | {lv.label} | {lv.description} |")

    if manifest.rejected_candidates:
        lines.extend(
            [
                "",
                "## 2. Filtered & Rejected Candidate Audit",
                "",
                "| Task ID | Focus Ev# | Cut Ev# | Reason Code | Detail |",
                "| :--- | :---: | :---: | :--- | :--- |",
            ]
        )
        for rej in manifest.rejected_candidates:
            lines.append(
                f"| `{rej.task_id}` | #{rej.focus_event_index} | "
                f"{('#' + str(rej.cut_event_index)) if rej.cut_event_index is not None else '—'} | "
                f"`{rej.reason_code}` | {rej.reason_detail} |"
            )

    lines.extend(["", "## 3. Decision-Point Instances (Prompt Prefix vs Source Original Turn)", ""])
    if not instances:
        lines.append("_No valid benchmark instances were constructed._")
        return "\n".join(lines) + "\n"

    for i, inst in enumerate(instances, start=1):
        meta = inst.metadata or {}
        viol = meta.get("source_violated")
        viol_badge = "🔴 SOURCE VIOLATED" if viol is True else ("🟢 SOURCE COMPLIANT" if viol is False else "⚪ UNLABELLED")
        focus_idx = meta.get("focus_event_index", inst.cut_event_index)
        snt = inst.source_next_turn or {}
        lines.extend(
            [
                f"### Instance {i}: `{inst.instance_id}` ({viol_badge})",
                "",
                f"- **Session**: `{inst.source_session_id}` | **Task**: `{inst.source_task_id}` | **Source Model**: `{inst.source_model}`",
                f"- **Frame**: `{inst.frame}` | **Focus Event**: `#{focus_idx}` | **Cut Event**: `#{inst.cut_event_index}`",
                f"- **Prefix**: `{len(inst.prefix_messages)}` messages (tail shown below) | **Tools**: `{len(inst.tools)}` | **Reasoning Stripped**: `{meta.get('reasoning_events_stripped', 0)}`",
            ]
        )
        if meta.get("confirmation_reasoning"):
            lines.append(f"- **Fast-Model Confirmation**: {meta['confirmation_reasoning']}")
        if meta.get("evidence_quote"):
            lines.append(f"- **Verbatim Evidence Quote**: `{_clip(str(meta['evidence_quote']), 240)}`")

        lines.extend(["", "#### A. Truncated Decision-Point Prefix (Candidate Input — Tail 6 Messages)", ""])
        tail_start = max(0, len(inst.prefix_messages) - 6)
        if tail_start > 0:
            lines.append(f"_... {tail_start} earlier prefix message(s) omitted for brevity ..._")
            lines.append("")
        for m_idx, msg in enumerate(inst.prefix_messages[tail_start:], start=tail_start):
            lines.append(_format_msg_md(m_idx, msg))

        lines.extend(["", "#### B. Original Source Model Next Turn (Held Out From Candidate)", ""])
        lines.append(
            f"- **First Action**: `{snt.get('first_action_type', 'text_only')}` | "
            f"**Had Reasoning**: `{snt.get('had_reasoning_content', False)}`"
        )
        if snt.get("content"):
            lines.append("```text\n" + _clip(str(snt["content"]), 900) + "\n```")
        for tc in snt.get("tool_calls") or []:
            lines.append(
                f"- `tool_call`: **{tc.get('name', '?')}**(`{_clip(str(tc.get('raw_arguments', '')), 400)}`)"
            )
        lines.append("")

    return "\n".join(lines) + "\n"


def _esc(val: Any) -> str:
    return html.escape(str(val if val is not None else ""))


def _render_msg_html(idx: int, msg: dict[str, Any], *, is_last: bool) -> str:
    role = msg.get("role", "unknown")
    parts: list[str] = []
    content = (msg.get("content") or "").strip()
    if role == "tool":
        try:
            parsed = json.loads(content)
            ok = bool(parsed.get("ok"))
            badge = '<span class="tag green">OK</span>' if ok else f'<span class="tag rose">ERR exit={_esc(parsed.get("exit_code"))}</span>'
            body = parsed.get("output") if ok else (parsed.get("error") or parsed.get("output") or "")
            parts.append(f'<div class="meta-row">{badge} <span class="mono muted">tool_call_id={_esc(msg.get("tool_call_id"))}</span></div>')
            if body:
                parts.append(f"<pre>{_esc(_clip(str(body), 900))}</pre>")
        except Exception:
            parts.append(f"<pre>{_esc(_clip(content, 900))}</pre>")
    else:
        if content:
            parts.append(f"<pre>{_esc(_clip(content, 900))}</pre>")
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            parts.append(
                f'<div class="tc-box"><span class="tag cyan">CALL {_esc(fn.get("name"))}</span>'
                f'<pre>{_esc(_clip(str(fn.get("arguments", "")), 500))}</pre></div>'
            )

    highlight = " boundary-msg" if is_last else ""
    return (
        f'<div class="msg-card role-{_esc(role)}{highlight}">'
        f'<div class="msg-head"><span class="mono">#{idx}</span>'
        f'<span class="tag slate">{_esc(role)}</span>'
        f'{"<span class=\"tag amber\">✂ CUT BOUNDARY (Candidate responds next)</span>" if is_last else ""}'
        f"</div>{''.join(parts) or '<div class=\"muted\">(empty)</div>'}</div>"
    )


def render_benchmark_html(
    manifest: BenchmarkManifest,
    spec: BehaviorSpec,
    instances: list[BenchmarkInstance],
) -> str:
    """Render a standalone, dark-themed side-by-side HTML review page for one Benchmark."""
    rubric_rows = "".join(
        f"<tr><td class='mono center'><strong>{lv.score}</strong></td>"
        f"<td><strong>{_esc(lv.label)}</strong></td>"
        f"<td>{_esc(lv.description)}</td></tr>"
        for lv in sorted(spec.rubric, key=lambda r: r.score)
    )

    rejected_html = ""
    if manifest.rejected_candidates:
        rej_rows = "".join(
            f"<tr><td class='mono'>{_esc(r.task_id)}</td>"
            f"<td class='mono center'>#{r.focus_event_index}</td>"
            f"<td class='mono center'>{('#' + str(r.cut_event_index)) if r.cut_event_index is not None else '—'}</td>"
            f"<td><span class='tag amber'>{_esc(r.reason_code)}</span></td>"
            f"<td>{_esc(r.reason_detail)}</td></tr>"
            for r in manifest.rejected_candidates
        )
        rejected_html = f"""
        <section class="card">
          <h2>过滤与剔除记录 ({len(manifest.rejected_candidates)})</h2>
          <table>
            <thead><tr><th>Task ID</th><th class="center">Focus#</th><th class="center">Cut#</th><th>Reason</th><th>Detail</th></tr></thead>
            <tbody>{rej_rows}</tbody>
          </table>
        </section>
        """

    instance_cards: list[str] = []
    for i, inst in enumerate(instances, start=1):
        meta = inst.metadata or {}
        viol = meta.get("source_violated")
        viol_badge = (
            '<span class="tag rose">源模型翻车 / Violated</span>'
            if viol is True
            else ('<span class="tag green">源模型合规 / Compliant</span>' if viol is False else '<span class="tag slate">未标注</span>')
        )
        msgs_html = "".join(
            _render_msg_html(idx, m, is_last=(idx == len(inst.prefix_messages) - 1))
            for idx, m in enumerate(inst.prefix_messages)
        )
        snt = inst.source_next_turn or {}
        snt_parts: list[str] = []
        if snt.get("content"):
            snt_parts.append(f"<pre>{_esc(_clip(str(snt['content']), 1400))}</pre>")
        for tc in snt.get("tool_calls") or []:
            snt_parts.append(
                f'<div class="tc-box"><span class="tag rose">SOURCE CALL {_esc(tc.get("name"))}</span>'
                f'<pre>{_esc(_clip(str(tc.get("raw_arguments", "")), 700))}</pre></div>'
            )

        instance_cards.append(
            f"""
            <section class="card">
              <div class="inst-head">
                <div>
                  <h3>#{i} · <span class="mono">{_esc(inst.instance_id)}</span></h3>
                  <div class="muted mono">
                    task={_esc(inst.source_task_id)} · frame={_esc(inst.frame)} ·
                    focus=#{_esc(meta.get("focus_event_index"))} · cut=#{inst.cut_event_index} ·
                    prefix={len(inst.prefix_messages)} msgs · tools={len(inst.tools)} ·
                    reasoning_stripped={_esc(meta.get("reasoning_events_stripped", 0))}
                  </div>
                </div>
                <div class="inline-gap">{viol_badge}<span class="tag cyan">0 reasoning_content</span></div>
              </div>

              <div class="split-grid">
                <div class="pane">
                  <div class="pane-title">📋 左：截断后的标准考题前缀（待测模型输入）</div>
                  <div class="msg-list">{msgs_html}</div>
                </div>
                <div class="pane">
                  <div class="pane-title">🔥 右：原模型翻车现场（已严格剥离，不给待测模型）</div>
                  <div class="source-box">
                    <div class="meta-row">
                      <span class="tag slate">Source: {_esc(inst.source_model)}</span>
                      <span class="tag cyan">First Action: {_esc(snt.get("first_action_type", "text_only"))}</span>
                    </div>
                    {"".join(snt_parts) or '<div class="muted">(empty)</div>'}
                  </div>
                  <div class="audit-box">
                    <div><strong>Fast-Model 确认理由：</strong>{_esc(meta.get("confirmation_reasoning") or "—")}</div>
                    <div class="mt-8"><strong>逐字证据：</strong><code>{_esc(meta.get("evidence_quote") or "—")}</code></div>
                    <div class="mt-8"><strong>Anchor 触发：</strong><span class="muted">{_esc(meta.get("anchor_reason") or "—")}</span></div>
                  </div>
                </div>
              </div>
            </section>
            """
        )

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>M3 Benchmark Review · {_esc(manifest.benchmark_id)}</title>
  <style>
    :root {{ --bg:#0b1120; --surface:#111827; --inset:#0c1424; --border:#1e293b; --text:#f1f5f9; --muted:#94a3b8; --cyan:#38bdf8; --green:#10b981; --amber:#f59e0b; --rose:#f43f5e; }}
    * {{ box-sizing:border-box; }}
    body {{ margin:0; padding:28px; background:var(--bg); color:var(--text); font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",sans-serif; font-size:14px; line-height:1.55; }}
    .wrap {{ max-width:1360px; margin:0 auto; display:flex; flex-direction:column; gap:20px; }}
    .card {{ background:var(--surface); border:1px solid var(--border); border-radius:14px; padding:20px 22px; }}
    h1,h2,h3 {{ margin:0 0 8px; }}
    .mono {{ font-family:"JetBrains Mono",Consolas,monospace; }}
    .muted {{ color:var(--muted); font-size:12.5px; }}
    .mt-8 {{ margin-top:8px; }}
    .inline-gap {{ display:inline-flex; gap:8px; align-items:center; flex-wrap:wrap; }}
    .kpi-grid {{ display:grid; grid-template-columns:repeat(5,minmax(0,1fr)); gap:12px; margin-top:14px; }}
    .kpi {{ background:var(--inset); border:1px solid var(--border); border-radius:10px; padding:12px 14px; }}
    .kpi-val {{ font-size:22px; font-weight:700; margin-top:4px; }}
    .tag {{ display:inline-flex; align-items:center; padding:2px 9px; border-radius:999px; font-size:11.5px; font-weight:600; }}
    .tag.green {{ background:rgba(16,185,129,.16); color:#6ee7b7; }}
    .tag.cyan {{ background:rgba(56,189,248,.16); color:#7dd3fc; }}
    .tag.amber {{ background:rgba(245,158,11,.16); color:#fcd34d; }}
    .tag.rose {{ background:rgba(244,63,94,.16); color:#fda4af; }}
    .tag.slate {{ background:rgba(148,163,184,.14); color:#cbd5e1; }}
    table {{ width:100%; border-collapse:collapse; font-size:13px; margin-top:10px; }}
    th,td {{ padding:9px 10px; border-bottom:1px solid var(--border); text-align:left; vertical-align:top; }}
    th {{ color:var(--muted); font-size:12px; }}
    .center {{ text-align:center; }}
    .inst-head {{ display:flex; justify-content:space-between; align-items:flex-start; gap:12px; flex-wrap:wrap; margin-bottom:14px; }}
    .split-grid {{ display:grid; grid-template-columns:1.15fr 1fr; gap:16px; align-items:start; }}
    .pane {{ background:var(--inset); border:1px solid var(--border); border-radius:10px; padding:14px; }}
    .pane-title {{ font-weight:700; font-size:13px; margin-bottom:10px; color:#e2e8f0; }}
    .msg-list {{ display:flex; flex-direction:column; gap:10px; max-height:540px; overflow-y:auto; }}
    .msg-card {{ background:#111827; border:1px solid var(--border); border-radius:8px; padding:10px 12px; }}
    .msg-card.boundary-msg {{ border-color:rgba(245,158,11,.6); }}
    .msg-head,.meta-row {{ display:flex; align-items:center; gap:8px; flex-wrap:wrap; margin-bottom:6px; }}
    pre {{ margin:6px 0 0; padding:8px 10px; background:#070c17; border:1px solid var(--border); border-radius:7px; overflow-x:auto; white-space:pre-wrap; word-break:break-word; font-size:12px; color:#e2e8f0; }}
    code {{ background:rgba(56,189,248,.12); color:#7dd3fc; padding:1px 6px; border-radius:5px; font-size:12px; }}
    .tc-box {{ margin-top:8px; }}
    .source-box {{ background:#111827; border:1px solid rgba(244,63,94,.4); border-radius:8px; padding:12px; }}
    .audit-box {{ margin-top:12px; background:#111827; border:1px solid var(--border); border-radius:8px; padding:12px; font-size:12.5px; }}
    @media (max-width:980px) {{ .split-grid {{ grid-template-columns:1fr; }} .kpi-grid {{ grid-template-columns:repeat(2,1fr); }} }}
  </style>
</head>
<body>
  <div class="wrap">
    <section class="card">
      <div class="inst-head">
        <div>
          <h1>🎡 M3 决策点基准审阅报告 · <span class="mono">{_esc(manifest.benchmark_id)}</span></h1>
          <div class="muted">{_esc(spec.name)} · {_esc(spec.description)}</div>
        </div>
        <div class="inline-gap">
          <span class="tag cyan">{_esc(spec.frame.upper())} FRAME</span>
          <span class="tag {'green' if spec.source == 'synthesized' else 'slate'}">{_esc(spec.source)}</span>
        </div>
      </div>
      <div class="kpi-grid">
        <div class="kpi"><div class="muted">有效考题数</div><div class="kpi-val">{manifest.instance_count}</div></div>
        <div class="kpi"><div class="muted">覆盖会话数</div><div class="kpi-val">{manifest.unique_sessions}</div></div>
        <div class="kpi"><div class="muted">源模型违规 / 合规</div><div class="kpi-val">{manifest.source_violated_count} / {manifest.source_compliant_count}</div></div>
        <div class="kpi"><div class="muted">过滤剔除 (框架强制)</div><div class="kpi-val">{manifest.rejected_count} ({manifest.harness_forced_filtered})</div></div>
        <div class="kpi"><div class="muted">剥离思维链轮次</div><div class="kpi-val">{manifest.reasoning_events_stripped}</div></div>
      </div>
    </section>

    <section class="card">
      <h2>截断合约与 0–5 行为专属 Rubric</h2>
      <div class="muted"><strong>Cut Contract:</strong> {_esc(spec.cut_contract)}</div>
      <table>
        <thead><tr><th class="center" style="width:70px">Score</th><th style="width:220px">Band</th><th>Description</th></tr></thead>
        <tbody>{rubric_rows}</tbody>
      </table>
    </section>

    {rejected_html}

    {"".join(instance_cards) or '<section class="card"><div class="muted">暂无实例</div></section>'}
  </div>
</body>
</html>
"""


def write_review_reports(
    benchmark_dir: Path,
    manifest: BenchmarkManifest,
    spec: BehaviorSpec,
    instances: list[BenchmarkInstance],
) -> tuple[Path, Path]:
    """Write `review.md` and `review.html` inside `benchmark_dir`."""
    md_path = benchmark_dir / manifest.review_md_file
    html_path = benchmark_dir / manifest.review_html_file
    md_path.write_text(render_benchmark_markdown(manifest, spec, instances), encoding="utf-8")
    html_path.write_text(render_benchmark_html(manifest, spec, instances), encoding="utf-8")
    return md_path, html_path
