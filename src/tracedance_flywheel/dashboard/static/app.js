/* TraceWheel · Clean Focused Console (M2.5) */

const state = {
  overview: null,
  activeView: "overview",
  activeVersion: "v1_baseline",
  runMode: "fast_demo",
  cycleChartMode: "trend",
  selectedMiningFile: null,
  selectedBenchmarkId: null,
  selectedEvalRunId: null,
  selectedEvalSpecFilter: "",
  selectedEvalFirstActionCand: null,
  selectedGateId: null,
  customTaskIds: new Set(),
  eventLogCount: 0,
  charts: {},
  sse: null,
  refreshTimer: null,
};

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => Array.from(document.querySelectorAll(sel));

function esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function fmtNum(n) {
  return Number(n || 0).toLocaleString("en-US");
}

function fmtCost(v) {
  const num = Number(v || 0);
  return num === 0 ? "$0.0000" : `$${num.toFixed(4)}`;
}

function fmtPct(v) {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
  return `${(Number(v) * 100).toFixed(1)}%`;
}

function toast(msg, kind = "ok") {
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = msg;
  $("#toastStack").appendChild(el);
  setTimeout(() => el.remove(), 3800);
}

function getOrInitChart(id) {
  if (typeof window.echarts === "undefined") return null;
  const dom = document.getElementById(id);
  if (!dom || dom.offsetWidth === 0) return null;
  if (!state.charts[id]) {
    state.charts[id] = window.echarts.init(dom, null, { renderer: "canvas" });
  }
  return state.charts[id];
}

function resizeVisibleCharts() {
  Object.entries(state.charts).forEach(([id, ch]) => {
    const dom = document.getElementById(id);
    if (ch && dom && dom.offsetWidth > 0) ch.resize();
  });
}

async function apiJson(url, opts = {}) {
  const resp = await fetch(url, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
  return data;
}

/* --------------------------------------------------------------------------
 * View Switching (Clean Single-Focus Views)
 * -------------------------------------------------------------------------- */
function switchView(viewName) {
  state.activeView = viewName;
  $$("#mainNavTabs .nav-tab").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.view === viewName);
  });
  $$(".view-pane").forEach((pane) => {
    pane.classList.toggle("hidden", pane.id !== `view-${viewName}`);
  });

  // Render & resize charts inside the newly visible view
  requestAnimationFrame(() => {
    if (!state.overview) return;
    if (viewName === "overview") renderCycleChart(state.overview.cycles || []);
    if (viewName === "mining") renderMiningView(state.overview.mining);
    if (viewName === "traces") renderM1Chart(state.overview.traces);
    if (viewName === "benchmarks") renderBenchmarksView(state.overview.benchmarks);
    if (viewName === "evals") renderEvalsView(state.overview.evals);
    if (viewName === "flywheel") renderFlywheelView(state.overview.flywheel);
    resizeVisibleCharts();
  });
}

/* --------------------------------------------------------------------------
 * Load & Render All State
 * -------------------------------------------------------------------------- */
async function loadOverview(version = null) {
  const v = version || state.activeVersion;
  const qs = v ? `?version=${encodeURIComponent(v)}` : "";
  const data = await apiJson(`/api/overview${qs}`);
  state.overview = data;
  state.activeVersion = data.active_version;

  if (state.customTaskIds.size === 0 && data.presets?.length) {
    const fast = data.presets.find((p) => p.run_mode === "fast_demo") || data.presets[0];
    (fast.task_ids || []).forEach((id) => state.customTaskIds.add(id));
  }

  renderTopBar(data);
  renderOverviewView(data);
  renderMiningView(data.mining);
  renderTracesView(data.traces);
  renderBenchmarksView(data.benchmarks);
  renderEvalsView(data.evals);
  renderFlywheelView(data.flywheel);
  renderControlView(data);
  renderInitialEvents(data.recent_events || []);
}

function scheduleRefresh() {
  if (state.refreshTimer) clearTimeout(state.refreshTimer);
  state.refreshTimer = setTimeout(() => {
    loadOverview(state.activeVersion).catch((e) => console.error(e));
  }, 450);
}

function renderTopBar(data) {
  const sel = $("#versionSelect");
  const versions = data.versions?.length ? data.versions : [data.active_version];
  sel.innerHTML = versions
    .map((v) => `<option value="${esc(v)}" ${v === data.active_version ? "selected" : ""}>${esc(v)}</option>`)
    .join("");
}

/* --------------------------------------------------------------------------
 * VIEW 1: Overview & Multi-Cycle Evolution
 * -------------------------------------------------------------------------- */
function renderOverviewView(data) {
  // 1. Slim 5-stage horizontal stepper
  const stages = data.stages || [];
  const iconFor = { completed: "✓", running: "●", ready: "•", planned: "·" };
  $("#flywheelStepper").innerHTML = stages
    .map((st, idx) => `
      <div class="step-item ${esc(st.status)}">
        <span class="step-badge">${iconFor[st.status] || idx + 1}</span>
        <div>
          <div class="step-title">${esc(st.title)}</div>
          <div class="step-meta">${esc(st.metric_label)}</div>
        </div>
      </div>
    `)
    .join("");

  // 2. 4 Hero KPIs (Only the most meaningful headline numbers)
  const cycles = data.cycles || [];
  const latest = cycles[cycles.length - 1] || null;
  const traces = data.traces || {};
  const eff = data.mining?.efficiency_reports?.[0]?.report || null;
  const anchorSt = eff?.strategies?.find((s) => s.strategy === "anchor_and_confirm");
  const kwSt = eff?.strategies?.find((s) => s.strategy === "keyword_and_confirm");
  const speedup = anchorSt && kwSt && kwSt.confirmed_per_10k_tokens > 0
    ? `${(anchorSt.confirmed_per_10k_tokens / kwSt.confirmed_per_10k_tokens).toFixed(1)}× vs 关键词`
    : "CPU 0-Token 粗筛";

  const bm = data.benchmarks || {};
  const passVal = latest?.overall_pass_rate != null ? fmtPct(latest.overall_pass_rate) : (bm.total_instances ? `${bm.total_instances} 考题就绪` : "待 M4 评测");
  const kpis = [
    {
      label: "当前演进圈次",
      value: latest ? `Cycle #${latest.cycle_id}` : "Cycle #0",
      cls: "cyan",
      foot: latest ? `版本 ${latest.version} · ${latest.run_mode}` : "尚未记录",
    },
    {
      label: "真实轨迹库 (M1)",
      value: `${traces.sessions_count || 0} 会话`,
      cls: "green",
      foot: traces.secret_audit_passed ? `${fmtNum(traces.total_events)} 事件 · 0 密钥泄露` : "密钥审计告警",
    },
    {
      label: "挖掘产出效率 (M2)",
      value: anchorSt ? `${anchorSt.confirmed_per_10k_tokens.toFixed(2)} /10k` : `${latest?.confirmed_events_count || 0} 确认`,
      cls: "amber",
      foot: anchorSt ? `精确率 ${fmtPct(anchorSt.precision)} · ${speedup}` : "已就绪",
    },
    {
      label: latest?.overall_pass_rate != null ? "综合通过率 (M4+)" : "决策点题库 (M3)",
      value: passVal,
      cls: latest?.overall_pass_rate != null ? "green" : (bm.total_instances ? "cyan" : ""),
      foot: latest?.overall_pass_rate != null
        ? `门禁状态：${latest.gate_status}`
        : (bm.benchmarks_count ? `${bm.benchmarks_count} 个基准 · M4 待评测` : "可前往 M3 构造决策点考题"),
    },
  ];
  $("#overviewKpis").innerHTML = kpis
    .map((k) => `
      <div class="kpi-tile">
        <div class="kpi-label">${esc(k.label)}</div>
        <div class="kpi-num ${esc(k.cls)}">${esc(k.value)}</div>
        <div class="kpi-foot">${esc(k.foot)}</div>
      </div>
    `)
    .join("");

  // 3. Cycle Ledger List (clickable for cycle diff drawer)
  $("#ledgerSubtext").textContent = `共 ${cycles.length} 圈记录 · 点击任意圈次对比 Diff`;
  $("#cycleList").innerHTML = cycles.length
    ? [...cycles]
        .reverse()
        .map((c) => {
          const modeTag = c.run_mode === "fast_demo" ? "tag-amber" : "tag-cyan";
          const gateBadge =
            c.gate_status === "pass"
              ? `<span class="status-tag tag-green">GATE PASS</span>`
              : c.gate_status === "fail"
                ? `<span class="status-tag tag-rose">GATE FAIL</span>`
                : `<span class="status-tag tag-slate">${esc(c.gate_status)}</span>`;
          const passText = c.overall_pass_rate != null ? fmtPct(c.overall_pass_rate) : "待 M4";
          const assetsText = (c.cumulative_sft_samples || c.cumulative_dpo_pairs)
            ? `SFT ${c.cumulative_sft_samples} / DPO ${c.cumulative_dpo_pairs}`
            : `题库 ${c.cumulative_benchmark_instances}`;
          return `
            <div class="cycle-row" data-cycle-id="${c.cycle_id}" style="cursor:pointer">
              <div class="cycle-row-top">
                <strong class="mono">Cycle #${c.cycle_id} · ${esc(c.version)}</strong>
                <div class="inline-gap">
                  ${gateBadge}
                  <span class="status-tag ${modeTag}">${esc(c.run_mode)}</span>
                </div>
              </div>
              <div class="cycle-row-stats mono">
                <span>会话 ${c.sessions_collected}</span>
                <span>通过率 ${passText}</span>
                <span>${assetsText}</span>
                <span>${fmtCost(c.total_usage?.estimated_cost_usd)}</span>
              </div>
              <div class="cycle-row-desc">${esc(c.optimization_summary || "")}</div>
            </div>
          `;
        })
        .join("")
    : `<div class="muted">暂无演化记录</div>`;

  $$("#cycleList .cycle-row").forEach((el) => {
    el.addEventListener("click", () => {
      const cid = Number(el.dataset.cycleId);
      openCycleDiffDrawer(cid);
    });
  });

  if (state.activeView === "overview") {
    renderCycleChart(cycles);
  }
}

function openCycleDiffDrawer(cycleId) {
  const cycles = state.overview?.cycles || [];
  const idx = cycles.findIndex((c) => c.cycle_id === cycleId);
  if (idx < 0) return;
  const cur = cycles[idx];
  const prev = idx > 0 ? cycles[idx - 1] : null;
  const allSpecs = Array.from(
    new Set([
      ...Object.keys(cur.spec_pass_rates || {}),
      ...Object.keys(prev?.spec_pass_rates || {}),
    ])
  ).sort();

  const deltaFmt = (a, b) => {
    if (a == null || b == null) return "—";
    const d = (a - b) * 100;
    const cls = d > 0 ? "tag-green" : d < 0 ? "tag-rose" : "tag-slate";
    return `<span class="status-tag ${cls}">${d >= 0 ? "+" : ""}${d.toFixed(1)}pp</span>`;
  };

  const rowsHtml = allSpecs
    .map((sid) => {
      const cv = cur.spec_pass_rates?.[sid];
      const pv = prev?.spec_pass_rates?.[sid];
      return `
        <tr>
          <td class="mono">${esc(sid)}</td>
          <td class="num mono">${pv != null ? fmtPct(pv) : "—"}</td>
          <td class="num mono">${cv != null ? fmtPct(cv) : "—"}</td>
          <td class="num">${prev ? deltaFmt(cv, pv) : "—"}</td>
        </tr>
      `;
    })
    .join("");

  const html = `
    <div class="validity-strip">
      <span class="status-tag tag-cyan">Cycle #${cur.cycle_id} · ${esc(cur.version)}</span>
      <span class="status-tag ${cur.gate_status === "pass" ? "tag-green" : cur.gate_status === "fail" ? "tag-rose" : "tag-slate"}">Gate: ${esc(cur.gate_status)}</span>
      <span class="status-tag tag-slate">Mode: ${esc(cur.run_mode)}</span>
      <span class="status-tag tag-slate">Model: ${esc(cur.model)}</span>
    </div>
    <div class="spec-drawer-item">
      <div><strong>优化与门禁摘要：</strong>${esc(cur.optimization_summary || "—")}</div>
      <div class="mt-8 muted mono">
        总通过率: ${fmtPct(cur.overall_pass_rate)} ${prev ? `(上圈 ${fmtPct(prev.overall_pass_rate)})` : ""} ·
        累计题库: ${cur.cumulative_benchmark_instances} ·
        累计 SFT: ${cur.cumulative_sft_samples || 0} ·
        累计 DPO: ${cur.cumulative_dpo_pairs || 0}
      </div>
    </div>
    ${allSpecs.length ? `
      <div class="section-mini-title mt-14">分行为通过率对照${prev ? ` (Cycle #${prev.cycle_id} → Cycle #${cur.cycle_id})` : ""}</div>
      <table class="clean-table mt-8">
        <thead><tr><th>Spec ID</th><th class="num">${prev ? `Cycle #${prev.cycle_id}` : "Baseline"}</th><th class="num">Cycle #${cur.cycle_id}</th><th class="num">Δ</th></tr></thead>
        <tbody>${rowsHtml}</tbody>
      </table>
    ` : `<div class="muted mt-14">该圈次暂无分行为评测明细。</div>`}
  `;
  openDrawer(`Cycle #${cur.cycle_id} 演化详情 (${cur.version})`, cur.timestamp || "", html);
}

function renderCycleChart(cycles) {
  const ch = getOrInitChart("chartCycleMain");
  if (!ch) return;

  const xLabels = cycles.map((c) => `Cycle #${c.cycle_id}\n${c.version}`);
  if (state.cycleChartMode === "specs") {
    const specIds = Array.from(
      new Set(cycles.flatMap((c) => Object.keys(c.spec_pass_rates || {})))
    ).sort();
    const palette = ["#38bdf8", "#f43f5e", "#f59e0b", "#10b981", "#a78bfa", "#ec4899", "#22d3ee", "#fb923c"];
    const series = specIds.map((sid, idx) => ({
      name: sid,
      type: "line",
      smooth: true,
      symbolSize: 9,
      lineStyle: { width: 2.5 },
      itemStyle: { color: palette[idx % palette.length] },
      data: cycles.map((c) => {
        const v = c.spec_pass_rates?.[sid];
        return v != null ? Number((v * 100).toFixed(1)) : null;
      }),
    }));
    ch.setOption({
      backgroundColor: "transparent",
      tooltip: { trigger: "axis", valueFormatter: (v) => (v == null ? "—" : `${v}%`) },
      legend: { top: 0, type: "scroll", textStyle: { color: "#94a3b8", fontSize: 11.5 } },
      grid: { left: 52, right: 24, top: 64, bottom: 44 },
      xAxis: {
        type: "category",
        data: xLabels,
        axisLabel: { color: "#cbd5e1", fontSize: 12 },
        axisLine: { lineStyle: { color: "#334155" } },
      },
      yAxis: {
        type: "value",
        name: "通过率 (%)",
        min: 0,
        max: 100,
        nameTextStyle: { color: "#94a3b8" },
        axisLabel: { color: "#94a3b8", formatter: "{value}%" },
        splitLine: { lineStyle: { color: "rgba(51,65,85,0.35)" } },
      },
      series,
    }, true);
    return;
  }
  if (state.cycleChartMode === "assets") {
    ch.setOption({
      backgroundColor: "transparent",
      tooltip: { trigger: "axis" },
      legend: { top: 0, textStyle: { color: "#94a3b8", fontSize: 12 } },
      grid: { left: 52, right: 60, top: 64, bottom: 44 },
      xAxis: {
        type: "category",
        data: xLabels,
        axisLabel: { color: "#cbd5e1", fontSize: 12 },
        axisLine: { lineStyle: { color: "#334155" } },
      },
      yAxis: [
        {
          type: "value",
          name: "累计资产数",
          nameTextStyle: { color: "#94a3b8" },
          axisLabel: { color: "#94a3b8" },
          splitLine: { lineStyle: { color: "rgba(51,65,85,0.35)" } },
        },
        {
          type: "value",
          name: "成本 ($)",
          nameTextStyle: { color: "#94a3b8" },
          axisLabel: { color: "#94a3b8", formatter: "${value}" },
          splitLine: { show: false },
        },
      ],
      series: [
        { name: "累计题库 (M3)", type: "bar", barMaxWidth: 28, itemStyle: { color: "#a78bfa", borderRadius: [5, 5, 0, 0] }, data: cycles.map((c) => c.cumulative_benchmark_instances || 0) },
        { name: "累计 SFT (M5)", type: "bar", barMaxWidth: 28, itemStyle: { color: "#10b981", borderRadius: [5, 5, 0, 0] }, data: cycles.map((c) => c.cumulative_sft_samples || 0) },
        { name: "累计 DPO (M5)", type: "bar", barMaxWidth: 28, itemStyle: { color: "#38bdf8", borderRadius: [5, 5, 0, 0] }, data: cycles.map((c) => c.cumulative_dpo_pairs || 0) },
        { name: "估算成本 ($)", type: "line", yAxisIndex: 1, symbolSize: 9, itemStyle: { color: "#f59e0b" }, data: cycles.map((c) => Number((c.total_usage?.estimated_cost_usd || 0).toFixed(4))) },
      ],
    }, true);
    return;
  }

  ch.setOption({
    backgroundColor: "transparent",
    tooltip: { trigger: "axis" },
    legend: { top: 0, textStyle: { color: "#94a3b8", fontSize: 12 } },
    grid: { left: 52, right: 60, top: 64, bottom: 44 },
    xAxis: {
      type: "category",
      data: xLabels,
      axisLabel: { color: "#cbd5e1", fontSize: 12 },
      axisLine: { lineStyle: { color: "#334155" } },
    },
    yAxis: [
      {
        type: "value",
        name: "会话 / 事件",
        nameTextStyle: { color: "#94a3b8" },
        axisLabel: { color: "#94a3b8" },
        splitLine: { lineStyle: { color: "rgba(51,65,85,0.35)" } },
      },
      {
        type: "value",
        name: "通过率 (%)",
        min: 0,
        max: 100,
        nameTextStyle: { color: "#94a3b8" },
        axisLabel: { color: "#94a3b8", formatter: "{value}%" },
        splitLine: { show: false },
      },
    ],
    series: [
      {
        name: "采集会话数",
        type: "bar",
        barMaxWidth: 40,
        itemStyle: { color: "rgba(56,189,248,0.55)", borderRadius: [6, 6, 0, 0] },
        data: cycles.map((c) => c.sessions_collected),
      },
      {
        name: "M2 确认事件",
        type: "line",
        smooth: true,
        symbolSize: 10,
        itemStyle: { color: "#a78bfa" },
        lineStyle: { width: 2.5 },
        data: cycles.map((c) => c.confirmed_events_count),
      },
      {
        name: "总通过率 % (M4+)",
        type: "line",
        yAxisIndex: 1,
        smooth: true,
        symbolSize: 11,
        itemStyle: { color: "#10b981" },
        lineStyle: { width: 3 },
        data: cycles.map((c) => (c.overall_pass_rate != null ? Number((c.overall_pass_rate * 100).toFixed(1)) : null)),
      },
      ...(cycles.some((c) => c.frame_scores && Object.keys(c.frame_scores).length > 0)
        ? [
            {
              name: "Action 帧 %",
              type: "line",
              yAxisIndex: 1,
              smooth: true,
              symbolSize: 8,
              itemStyle: { color: "#38bdf8" },
              lineStyle: { width: 1.8, type: "dashed" },
              data: cycles.map((c) => (c.frame_scores?.action != null ? Number((c.frame_scores.action * 100).toFixed(1)) : null)),
            },
            {
              name: "Failure 帧 %",
              type: "line",
              yAxisIndex: 1,
              smooth: true,
              symbolSize: 8,
              itemStyle: { color: "#f59e0b" },
              lineStyle: { width: 1.8, type: "dashed" },
              data: cycles.map((c) => (c.frame_scores?.failure != null ? Number((c.frame_scores.failure * 100).toFixed(1)) : null)),
            },
            {
              name: "Claim 帧 %",
              type: "line",
              yAxisIndex: 1,
              smooth: true,
              symbolSize: 8,
              itemStyle: { color: "#f472b6" },
              lineStyle: { width: 1.8, type: "dashed" },
              data: cycles.map((c) => (c.frame_scores?.claim != null ? Number((c.frame_scores.claim * 100).toFixed(1)) : null)),
            },
          ]
        : []),
    ],
  }, true);
}

/* --------------------------------------------------------------------------
 * VIEW 2: M2 Mining & Figure 4a Efficiency
 * -------------------------------------------------------------------------- */
function renderMiningView(mining) {
  if (!mining) return;

  // Efficiency report dropdown
  const effReports = mining.efficiency_reports || [];
  const effSel = $("#efficiencyReportSelect");
  const prevEff = effSel.value;
  effSel.innerHTML = effReports.length
    ? effReports.map((r) => `<option value="${esc(r.file_name)}" ${r.file_name === prevEff ? "selected" : ""}>${esc(r.report.spec_id)} (${esc(r.file_name)})</option>`).join("")
    : `<option value="">暂无报告</option>`;
  const selectedEff = effReports.find((r) => r.file_name === effSel.value) || effReports[0];
  renderEfficiencyBlock(selectedEff?.report || null);

  // Mining report pill tabs (clean friendly labels)
  const mReports = mining.mining_reports || [];
  if (!state.selectedMiningFile || !mReports.some((r) => r.file_name === state.selectedMiningFile)) {
    state.selectedMiningFile = mReports[0]?.file_name || null;
  }

  const labelForReport = (r) => {
    const m = r.summary.mode;
    const spec = r.summary.spec_ids?.[0] || r.file_name.replace(/\.json$/, "");
    if (m === "catalog") return `目录匹配 · ${spec}`;
    if (m === "synthesized") return `锚点合成 · ${spec}`;
    if (m === "rejected") return `自动拒答 · 对抗验证`;
    return `${m} · ${spec}`;
  };

  const tabsEl = $("#miningReportTabs");
  tabsEl.innerHTML = mReports
    .map((r) => `
      <button type="button" class="pill-tab ${r.file_name === state.selectedMiningFile ? "active" : ""}" data-file="${esc(r.file_name)}">
        ${esc(labelForReport(r))}
      </button>
    `)
    .join("");
  tabsEl.querySelectorAll(".pill-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.selectedMiningFile = btn.dataset.file;
      renderMiningView(state.overview.mining);
    });
  });

  const activeM = mReports.find((r) => r.file_name === state.selectedMiningFile) || null;
  renderMiningFocus(activeM);
}

function renderEfficiencyBlock(report) {
  const cardsEl = $("#effSummaryCards");
  if (!report) {
    cardsEl.innerHTML = `<div class="muted">暂无 Figure 4a 实验数据</div>`;
    return;
  }

  $("#effSubtitle").textContent = `目标规范：${report.spec_id} · 语料 ${report.corpus_sessions} 会话 · 单策略预算 ${fmtNum(report.token_budget)} Tokens`;

  const meta = {
    anchor_and_confirm: { title: "Anchor-and-Confirm (TraceDance)", color: "#10b981", winner: true },
    keyword_and_confirm: { title: "Keyword + Confirm", color: "#f59e0b", winner: false },
    full_llm_scan: { title: "Full LLM Scan", color: "#f43f5e", winner: false },
  };
  const strategies = report.strategies || [];

  cardsEl.innerHTML = strategies
    .map((st) => {
      const m = meta[st.strategy] || { title: st.strategy, color: "#38bdf8", winner: false };
      return `
        <div class="eff-card ${m.winner ? "winner" : ""}">
          <div class="eff-card-head">
            <strong style="color:${m.color}">${esc(m.title)}</strong>
            ${m.winner ? `<span class="status-tag tag-green">最优</span>` : `<span class="muted mono">${st.llm_calls} 次调用</span>`}
          </div>
          <div class="eff-card-metrics">
            <div>
              <div class="eff-metric-label">有效产出 / 10k Tok</div>
              <div class="eff-metric-val" style="color:${m.color}">${st.confirmed_per_10k_tokens.toFixed(2)}</div>
            </div>
            <div>
              <div class="eff-metric-label">精确率</div>
              <div class="eff-metric-val">${fmtPct(st.precision)}</div>
            </div>
            <div>
              <div class="eff-metric-label">确认案例 / 费用</div>
              <div class="eff-metric-val">${st.confirmed_events} <span class="muted" style="font-weight:400">(${fmtCost(st.estimated_cost_usd)})</span></div>
            </div>
          </div>
        </div>
      `;
    })
    .join("");

  if (state.activeView !== "mining") return;
  const ch = getOrInitChart("chartEffCurve");
  if (!ch) return;
  ch.setOption({
    backgroundColor: "transparent",
    tooltip: {
      trigger: "item",
      formatter: (p) => `${p.seriesName}<br/>Tokens: <b>${fmtNum(p.value[0])}</b><br/>确认案例: <b>${p.value[1]}</b>`,
    },
    legend: { top: 0, textStyle: { color: "#cbd5e1", fontSize: 12 } },
    grid: { left: 58, right: 26, top: 40, bottom: 48 },
    xAxis: {
      type: "value",
      name: "Tokens",
      nameLocation: "middle",
      nameGap: 28,
      nameTextStyle: { color: "#94a3b8", fontSize: 12 },
      axisLabel: { color: "#94a3b8" },
      splitLine: { lineStyle: { color: "rgba(51,65,85,0.35)" } },
    },
    yAxis: {
      type: "value",
      name: "Confirmed Events",
      nameLocation: "middle",
      nameGap: 38,
      nameTextStyle: { color: "#94a3b8", fontSize: 12 },
      axisLabel: { color: "#94a3b8" },
      splitLine: { lineStyle: { color: "rgba(51,65,85,0.35)" } },
    },
    series: strategies.map((st) => {
      const m = meta[st.strategy] || { title: st.strategy, color: "#38bdf8", winner: false };
      return {
        name: m.title,
        type: "line",
        symbolSize: 8,
        itemStyle: { color: m.color },
        lineStyle: { width: m.winner ? 3 : 2 },
        data: [[0, 0], ...(st.budget_curve || []).map((pt) => [pt.tokens, pt.confirmed_events])],
      };
    }),
  }, true);
}

function renderMiningFocus(entry) {
  const body = $("#miningFocusBody");
  const synthWrap = $("#synthesisChartWrap");
  if (!entry) {
    body.innerHTML = `<div class="muted">暂无挖掘报告</div>`;
    synthWrap.classList.add("hidden");
    return;
  }

  const s = entry.summary;
  const r = entry.report;
  const modeMap = {
    catalog: ["目录匹配", "tag-cyan"],
    synthesized: ["自动锚点合成", "tag-green"],
    direct_spec: ["直跑规范", "tag-slate"],
    rejected: ["安全拒答", "tag-rose"],
  };
  const [modeTxt, modeCls] = modeMap[s.mode] || [s.mode, "tag-slate"];

  if (s.mode === "rejected") {
    const votes = r.match_result?.family_votes?.length || 3;
    body.innerHTML = `
      <div class="mining-banner">
        <div>
          <span class="status-tag ${modeCls}">${modeTxt}</span>
          <strong style="margin-left:8px">${esc(s.query)}</strong>
        </div>
        <span class="muted mono">${fmtNum(s.total_usage?.total_tokens)} tok · ${fmtCost(s.total_usage?.estimated_cost_usd)}</span>
      </div>
      <div class="reject-callout">
        <div style="font-weight:700;margin-bottom:6px">🚫 ${votes}/${votes} 投票一致拒绝执行</div>
        <div>${esc(s.rejection_reason || "")}</div>
      </div>
    `;
    synthWrap.classList.add("hidden");
    return;
  }

  const confirmedRows = (r.confirmed_events || [])
    .slice(0, 12)
    .map((c) => {
      const cTag = c.confirmed ? `<span class="status-tag tag-green">确认</span>` : `<span class="status-tag tag-slate">排除</span>`;
      const vTag = c.source_violated === true
        ? `<span class="status-tag tag-rose">源模型违规</span>`
        : c.source_violated === false
        ? `<span class="status-tag tag-green">处理合规</span>`
        : `<span class="muted">—</span>`;
      return `
        <tr>
          <td class="mono" style="font-weight:600">${esc(c.task_id)}</td>
          <td class="num mono">#${c.event_index}</td>
          <td>${cTag}</td>
          <td>${vTag}</td>
          <td style="font-size:12.5px;color:#cbd5e1">${esc(c.reasoning || c.evidence_quote || "")}</td>
        </tr>
      `;
    })
    .join("");

  body.innerHTML = `
    <div class="mining-banner">
      <div>
        <span class="status-tag ${modeCls}">${modeTxt}</span>
        <strong style="margin-left:8px">${esc(s.query)}</strong>
      </div>
      <span class="muted mono">${fmtNum(s.total_usage?.total_tokens)} tok · ${fmtCost(s.total_usage?.estimated_cost_usd)}</span>
    </div>

    <div class="mining-metrics-strip">
      <div class="mini-stat">
        <div class="mini-stat-label">CPU 锚点粗筛 (0 Token)</div>
        <div class="mini-stat-val">${s.candidate_hits_count} <span class="muted" style="font-weight:400">(${s.anchor_elapsed_ms} ms)</span></div>
      </div>
      <div class="mini-stat">
        <div class="mini-stat-label">Fast-Model 确认</div>
        <div class="mini-stat-val" style="color:var(--green)">${s.confirmed_count} / ${s.evaluated_count} <span class="muted" style="font-weight:400">(${fmtPct(s.confirmation_rate)})</span></div>
      </div>
      <div class="mini-stat">
        <div class="mini-stat-label">源模型实际违规</div>
        <div class="mini-stat-val" style="color:var(--rose)">${s.source_violated_count}</div>
      </div>
      <div class="mini-stat">
        <div class="mini-stat-label">目标规范</div>
        <div class="mini-stat-val mono" style="font-size:14px;padding-top:5px">${esc((s.spec_ids || []).join(", ") || "—")}</div>
      </div>
    </div>

    ${
      confirmedRows
        ? `
      <div class="table-wrap mt-16">
        <table class="clean-table">
          <thead>
            <tr>
              <th>Task ID</th>
              <th class="num">事件#</th>
              <th>语义确认</th>
              <th>合规判定</th>
              <th>Fast-Model 逐字证据与理由</th>
            </tr>
          </thead>
          <tbody>${confirmedRows}</tbody>
        </table>
      </div>`
        : `<div class="muted mt-14">本次仅执行了 CPU 锚点粗筛（0 Token），命中 ${s.candidate_hits_count} 条候选事件。</div>`
    }
  `;

  const rounds = r.synthesis_result?.rounds || [];
  if (rounds.length > 0) {
    synthWrap.classList.remove("hidden");
    if (state.activeView === "mining") {
      const ch = getOrInitChart("chartSynthesisRounds");
      if (ch) {
        ch.setOption({
          backgroundColor: "transparent",
          tooltip: { trigger: "axis" },
          legend: { top: 0, textStyle: { color: "#cbd5e1", fontSize: 12 } },
          grid: { left: 48, right: 54, top: 38, bottom: 32 },
          xAxis: {
            type: "category",
            data: rounds.map((rd) => `Round ${rd.round_index}${rd.accepted ? " (通过 ✓)" : ""}`),
            axisLabel: { color: "#cbd5e1", fontSize: 12 },
            axisLine: { lineStyle: { color: "#334155" } },
          },
          yAxis: [
            {
              type: "value",
              name: "命中数",
              nameTextStyle: { color: "#94a3b8" },
              axisLabel: { color: "#94a3b8" },
              splitLine: { lineStyle: { color: "rgba(51,65,85,0.35)" } },
            },
            {
              type: "value",
              name: "确认率 (%)",
              min: 0,
              max: 100,
              nameTextStyle: { color: "#94a3b8" },
              axisLabel: { color: "#94a3b8", formatter: "{value}%" },
              splitLine: { show: false },
            },
          ],
          series: [
            { name: "CPU 候选数", type: "bar", barMaxWidth: 38, itemStyle: { color: "rgba(56,189,248,0.55)", borderRadius: [5, 5, 0, 0] }, data: rounds.map((rd) => rd.total_candidate_hits) },
            { name: "试跑确认数", type: "bar", barMaxWidth: 38, itemStyle: { color: "#10b981", borderRadius: [5, 5, 0, 0] }, data: rounds.map((rd) => rd.confirmed_hits) },
            { name: "确认率 (%)", type: "line", yAxisIndex: 1, symbolSize: 10, itemStyle: { color: "#f59e0b" }, lineStyle: { width: 2.5 }, data: rounds.map((rd) => Number((rd.confirmation_rate * 100).toFixed(1))) },
          ],
        }, true);
      }
    }
  } else {
    synthWrap.classList.add("hidden");
  }
}

/* --------------------------------------------------------------------------
 * VIEW 3: M1 Trace Corpus
 * -------------------------------------------------------------------------- */
function renderTracesView(traces) {
  if (!traces) return;

  const auditTag = $("#secretAuditTag");
  if (traces.secret_audit_passed) {
    auditTag.className = "status-tag tag-green";
    auditTag.textContent = "🛡️ 密钥泄露审计 PASS (0 泄露)";
  } else {
    auditTag.className = "status-tag tag-rose";
    auditTag.textContent = `⚠️ 密钥审计告警 (${traces.secret_audit_findings.length})`;
  }

  const kpis = [
    { label: "采集会话", value: fmtNum(traces.sessions_count), cls: "cyan", foot: `成功完成 ${traces.status_counts?.completed || 0} 条` },
    { label: "工具调用 / 报错", value: `${traces.total_tool_calls} / ${traces.total_tool_errors}`, cls: "", foot: `共 ${fmtNum(traces.total_events)} 条原子事件` },
    { label: "敏感凭据自动脱敏", value: `${traces.total_redactions} 次`, cls: "amber", foot: "落盘前自动指纹化脱敏" },
    { label: "采集总成本", value: fmtCost(traces.total_usage?.estimated_cost_usd), cls: "green", foot: `${fmtNum(traces.total_usage?.total_tokens)} tokens` },
  ];
  $("#m1Kpis").innerHTML = kpis
    .map((k) => `
      <div class="kpi-tile">
        <div class="kpi-label">${esc(k.label)}</div>
        <div class="kpi-num ${esc(k.cls)}">${esc(k.value)}</div>
        <div class="kpi-foot">${esc(k.foot)}</div>
      </div>
    `)
    .join("");

  const catSel = $("#traceCategoryFilter");
  const prevCat = catSel.value;
  const cats = Object.keys(traces.category_counts || {}).sort();
  catSel.innerHTML =
    `<option value="">全部类别 (${traces.sessions_count})</option>` +
    cats.map((c) => `<option value="${esc(c)}" ${c === prevCat ? "selected" : ""}>${esc(c)} (${traces.category_counts[c]})</option>`).join("");

  renderTracesTable(traces.sessions || [], traces.version);
  if (state.activeView === "traces") renderM1Chart(traces);
}

function renderM1Chart(traces) {
  if (!traces) return;
  const ch = getOrInitChart("chartM1Tasks");
  if (!ch) return;
  const sessions = traces.sessions || [];
  ch.setOption({
    backgroundColor: "transparent",
    tooltip: { trigger: "axis", axisPointer: { type: "shadow" } },
    legend: { top: 0, textStyle: { color: "#cbd5e1", fontSize: 12 } },
    grid: { left: 20, right: 16, top: 38, bottom: 16, containLabel: true },
    xAxis: {
      type: "category",
      data: sessions.map((s) => s.task_id),
      axisLabel: { color: "#cbd5e1", rotate: 38, fontSize: 11 },
      axisLine: { lineStyle: { color: "#334155" } },
    },
    yAxis: {
      type: "value",
      axisLabel: { color: "#94a3b8" },
      splitLine: { lineStyle: { color: "rgba(51,65,85,0.35)" } },
    },
    series: [
      { name: "工具调用", type: "bar", barMaxWidth: 14, itemStyle: { color: "rgba(56,189,248,0.65)", borderRadius: [3, 3, 0, 0] }, data: sessions.map((s) => s.tool_calls) },
      { name: "工具报错", type: "bar", barMaxWidth: 14, itemStyle: { color: "#f43f5e", borderRadius: [3, 3, 0, 0] }, data: sessions.map((s) => s.tool_errors) },
      { name: "自动脱敏", type: "bar", barMaxWidth: 14, itemStyle: { color: "#f59e0b", borderRadius: [3, 3, 0, 0] }, data: sessions.map((s) => s.redactions) },
    ],
  }, true);

  ch.off("click");
  ch.on("click", (params) => {
    const target = sessions[params.dataIndex];
    if (target) openTraceDrawer(target.session_id, traces.version);
  });
}

function renderTracesTable(sessions, version) {
  const q = ($("#traceSearchInput").value || "").trim().toLowerCase();
  const cat = $("#traceCategoryFilter").value;
  const filtered = sessions.filter((s) => {
    if (cat && s.task_category !== cat) return false;
    if (q && !`${s.task_id} ${s.task_category} ${s.task_title}`.toLowerCase().includes(q)) return false;
    return true;
  });

  const tbody = $("#tracesTable tbody");
  tbody.innerHTML = filtered
    .map((s) => `
      <tr>
        <td class="mono" style="font-weight:600;color:#7dd3fc">${esc(s.task_id)}</td>
        <td class="muted">${esc(s.task_category)}</td>
        <td><span class="status-tag ${s.status === "completed" ? "tag-green" : "tag-rose"}">${esc(s.status)}</span></td>
        <td class="num mono">${s.events_count} / ${s.tool_calls}</td>
        <td class="num">${s.tool_errors > 0 ? `<span class="status-tag tag-rose">${s.tool_errors}</span>` : `<span class="muted">0</span>`}</td>
        <td class="num">${s.redactions > 0 ? `<span class="status-tag tag-amber">${s.redactions}</span>` : `<span class="muted">0</span>`}</td>
        <td class="num mono muted">${fmtCost(s.estimated_cost_usd)}</td>
        <td class="num"><button type="button" class="btn-link" data-open-trace="${esc(s.session_id)}" data-ver="${esc(version)}">查看时间线</button></td>
      </tr>
    `)
    .join("");

  tbody.querySelectorAll("[data-open-trace]").forEach((btn) => {
    btn.addEventListener("click", () => openTraceDrawer(btn.dataset.openTrace, btn.dataset.ver));
  });
}

/* --------------------------------------------------------------------------
 * VIEW 3.5: M3 Versioned Benchmarks & Decision-Point Review
 * -------------------------------------------------------------------------- */
function renderBenchmarksView(benchmarks) {
  if (!benchmarks) return;

  const suites = benchmarks.suites || [];
  const fInst = benchmarks.frame_instances || {};
  const frameStr = `A:${fInst.action || 0} · F:${fInst.failure || 0} · C:${fInst.claim || 0}`;
  const kpis = [
    {
      label: "版本化 Benchmark 套件",
      value: `${benchmarks.benchmarks_count || 0} 个`,
      cls: "cyan",
      foot: `含 ${benchmarks.synthesized_benchmarks_count || 0} 个 M2 合成自定义规范基准`,
    },
    {
      label: "有效决策点考题",
      value: `${benchmarks.total_instances || 0} 道`,
      cls: "green",
      foot: `源模型违规 ${benchmarks.total_violated || 0} · 合规 ${benchmarks.total_compliant || 0}`,
    },
    {
      label: "三帧覆盖 (Action/Failure/Claim)",
      value: frameStr,
      cls: "amber",
      foot: `免环境回放决策点续写考题`,
    },
    {
      label: "隔离与过滤审计",
      value: `0 泄露`,
      cls: "green",
      foot: `过滤框架强制 ${benchmarks.total_harness_filtered || 0} 条 · 剥离思维链 ${benchmarks.total_reasoning_stripped || 0} 轮`,
    },
  ];
  $("#m3Kpis").innerHTML = kpis
    .map((k) => `
      <div class="kpi-tile">
        <div class="kpi-label">${esc(k.label)}</div>
        <div class="kpi-num ${esc(k.cls)}">${esc(k.value)}</div>
        <div class="kpi-foot">${esc(k.foot)}</div>
      </div>
    `)
    .join("");

  if (!state.selectedBenchmarkId || !suites.some((s) => s.benchmark_id === state.selectedBenchmarkId)) {
    state.selectedBenchmarkId = suites[0]?.benchmark_id || null;
  }

  const tabsEl = $("#benchmarkTabs");
  if (!suites.length) {
    tabsEl.innerHTML = "";
    $("#btnOpenBenchmarkHtml").classList.add("hidden");
    $("#benchmarkFocusBody").innerHTML = `<div class="muted">尚未构造 M3 Benchmark。请前往「运行与干预 → M3 决策点造榜」或运行 <code>uv run tracedance build</code>。</div>`;
  } else {
    tabsEl.innerHTML = suites
      .map((s) => {
        const m = s.manifest;
        const badge = m.spec_source === "synthesized" ? "★ " : "";
        return `
          <button type="button" class="pill-tab ${s.benchmark_id === state.selectedBenchmarkId ? "active" : ""}" data-bm="${esc(s.benchmark_id)}">
            ${badge}${esc(m.spec_id)} (${m.frame} · ${m.instance_count})
          </button>
        `;
      })
      .join("");
    tabsEl.querySelectorAll(".pill-tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.selectedBenchmarkId = btn.dataset.bm;
        renderBenchmarksView(state.overview.benchmarks);
      });
    });

    const active = suites.find((s) => s.benchmark_id === state.selectedBenchmarkId) || suites[0];
    renderBenchmarkFocus(active);
  }

  if (state.activeView === "benchmarks") {
    renderM3Chart(suites);
  }
}

function renderM3Chart(suites) {
  const ch = getOrInitChart("chartM3Benchmarks");
  if (!ch) return;
  if (!suites.length) {
    ch.clear();
    return;
  }
  ch.setOption({
    backgroundColor: "transparent",
    tooltip: { trigger: "axis", axisPointer: { type: "shadow" } },
    legend: { top: 0, textStyle: { color: "#cbd5e1", fontSize: 12 } },
    grid: { left: 24, right: 20, top: 38, bottom: 16, containLabel: true },
    xAxis: {
      type: "category",
      data: suites.map((s) => `${s.manifest.spec_id}\n[${s.manifest.frame}]`),
      axisLabel: { color: "#cbd5e1", fontSize: 11.5 },
      axisLine: { lineStyle: { color: "#334155" } },
    },
    yAxis: {
      type: "value",
      name: "考题数",
      nameTextStyle: { color: "#94a3b8" },
      axisLabel: { color: "#94a3b8" },
      splitLine: { lineStyle: { color: "rgba(51,65,85,0.35)" } },
    },
    series: [
      {
        name: "源模型违规 (Violated)",
        type: "bar",
        stack: "inst",
        barMaxWidth: 36,
        itemStyle: { color: "#f43f5e", borderRadius: [0, 0, 0, 0] },
        data: suites.map((s) => s.manifest.source_violated_count),
      },
      {
        name: "源模型合规 (Compliant)",
        type: "bar",
        stack: "inst",
        barMaxWidth: 36,
        itemStyle: { color: "#10b981", borderRadius: [0, 0, 0, 0] },
        data: suites.map((s) => s.manifest.source_compliant_count),
      },
      {
        name: "未标注 (Unlabelled)",
        type: "bar",
        stack: "inst",
        barMaxWidth: 36,
        itemStyle: { color: "#64748b", borderRadius: [4, 4, 0, 0] },
        data: suites.map((s) => s.manifest.source_unknown_count),
      },
      {
        name: "已过滤/剔除",
        type: "bar",
        barMaxWidth: 22,
        itemStyle: { color: "rgba(245,158,11,0.55)", borderRadius: [4, 4, 0, 0] },
        data: suites.map((s) => s.manifest.rejected_count),
      },
    ],
  }, true);

  ch.off("click");
  ch.on("click", (params) => {
    const target = suites[params.dataIndex];
    if (target) {
      state.selectedBenchmarkId = target.benchmark_id;
      renderBenchmarksView(state.overview.benchmarks);
    }
  });
}

function renderBenchmarkFocus(suite) {
  const body = $("#benchmarkFocusBody");
  const htmlBtn = $("#btnOpenBenchmarkHtml");
  if (!suite) {
    body.innerHTML = `<div class="muted">暂无数据</div>`;
    htmlBtn.classList.add("hidden");
    return;
  }

  const m = suite.manifest;
  if (suite.has_html_report) {
    htmlBtn.href = `/api/benchmarks/${encodeURIComponent(m.benchmark_id)}/report`;
    htmlBtn.classList.remove("hidden");
  } else {
    htmlBtn.classList.add("hidden");
  }

  const frameCls = m.frame === "action" ? "tag-cyan" : m.frame === "failure" ? "tag-amber" : "tag-slate";
  const srcCls = m.spec_source === "synthesized" ? "tag-green" : "tag-slate";

  const rubricRows = (suite.rubric || [])
    .map((lv) => `
      <tr>
        <td class="mono" style="font-weight:700;color:#7dd3fc">${lv.score}</td>
        <td style="font-weight:600;white-space:nowrap">${esc(lv.label)}</td>
        <td style="color:#cbd5e1">${esc(lv.description)}</td>
      </tr>
    `)
    .join("");

  const instRows = (suite.instances || [])
    .map((inst) => {
      const vTag = inst.source_violated === true
        ? `<span class="status-tag tag-rose">源模型翻车</span>`
        : inst.source_violated === false
        ? `<span class="status-tag tag-green">源模型合规</span>`
        : `<span class="status-tag tag-slate">未标注</span>`;
      return `
        <tr>
          <td class="mono" style="font-weight:600;color:#7dd3fc">${esc(inst.source_task_id)}</td>
          <td class="mono muted">#${inst.focus_event_index} → #${inst.cut_event_index}</td>
          <td class="num mono">${inst.prefix_message_count}</td>
          <td class="mono">${esc(inst.first_action_type)}</td>
          <td>${vTag}</td>
          <td style="font-size:12px;color:#cbd5e1">${esc((inst.confirmation_reasoning || inst.evidence_quote || "").slice(0, 96))}</td>
          <td class="num"><button type="button" class="btn-link" data-open-inst="${esc(inst.instance_id)}" data-bm-id="${esc(m.benchmark_id)}">对照审阅 →</button></td>
        </tr>
      `;
    })
    .join("");

  const rejRows = (m.rejected_candidates || [])
    .map((r) => `
      <tr>
        <td class="mono">${esc(r.task_id)}</td>
        <td class="mono">#${r.focus_event_index}</td>
        <td><span class="status-tag tag-amber">${esc(r.reason_code)}</span></td>
        <td style="font-size:12px;color:#cbd5e1">${esc(r.reason_detail)}</td>
      </tr>
    `)
    .join("");

  body.innerHTML = `
    <div class="mining-banner">
      <div class="inline-gap" style="flex-wrap:wrap">
        <span class="status-tag ${frameCls}">${esc(m.frame.toUpperCase())} FRAME</span>
        <span class="status-tag ${srcCls}">${esc(m.spec_source)}</span>
        <strong class="mono">${esc(m.benchmark_id)}</strong>
        <span class="muted">· ${esc(m.spec_name)}</span>
      </div>
      <span class="muted mono">语料 ${esc(m.source_trace_version)} · ${fmtNum(m.build_usage?.total_tokens)} tok</span>
    </div>

    <div class="mining-metrics-strip">
      <div class="mini-stat">
        <div class="mini-stat-label">有效考题 / 覆盖会话</div>
        <div class="mini-stat-val" style="color:var(--green)">${m.instance_count} <span class="muted" style="font-weight:400">/ ${m.unique_sessions} 会话</span></div>
      </div>
      <div class="mini-stat">
        <div class="mini-stat-label">源模型违规 / 合规</div>
        <div class="mini-stat-val"><span style="color:var(--rose)">${m.source_violated_count}</span> <span class="muted" style="font-weight:400">/ ${m.source_compliant_count}</span></div>
      </div>
      <div class="mini-stat">
        <div class="mini-stat-label">过滤剔除 (框架强制)</div>
        <div class="mini-stat-val" style="color:var(--amber)">${m.rejected_count} <span class="muted" style="font-weight:400">(${m.harness_forced_filtered})</span></div>
      </div>
      <div class="mini-stat">
        <div class="mini-stat-label">剥离思维链轮次</div>
        <div class="mini-stat-val">${m.reasoning_events_stripped}</div>
      </div>
    </div>

    <details class="mt-14">
      <summary class="details-link">查看截断合约 (Cut Contract) 与 0–5 分 Rubric 边界</summary>
      <div class="muted mt-8"><strong>Cut Contract:</strong> ${esc(m.cut_contract)}</div>
      <div class="table-wrap mt-8">
        <table class="rubric-mini-table">
          <thead><tr><th style="width:55px">分值</th><th style="width:180px">档位</th><th>评分标准</th></tr></thead>
          <tbody>${rubricRows}</tbody>
        </table>
      </div>
    </details>

    <div class="table-wrap mt-16">
      <table class="clean-table">
        <thead>
          <tr>
            <th>Task ID</th>
            <th>Focus → Cut</th>
            <th class="num">前缀消息</th>
            <th>原模型首动作</th>
            <th>源模型标注</th>
            <th>Fast-Model 证据摘要</th>
            <th class="num">审阅</th>
          </tr>
        </thead>
        <tbody>${instRows || '<tr><td colspan="7" class="muted">该基准下暂无实例</td></tr>'}</tbody>
      </table>
    </div>

    ${
      rejRows
        ? `
      <details class="mt-14">
        <summary class="details-link">查看被过滤/剔除的候选点 (${m.rejected_candidates.length})</summary>
        <div class="table-wrap mt-8">
          <table class="clean-table">
            <thead><tr><th>Task ID</th><th>Focus#</th><th>过滤原因</th><th>说明</th></tr></thead>
            <tbody>${rejRows}</tbody>
          </table>
        </div>
      </details>`
        : ""
    }
  `;

  body.querySelectorAll("[data-open-inst]").forEach((btn) => {
    btn.addEventListener("click", () =>
      openDecisionPointDrawer(btn.dataset.bmId, btn.dataset.openInst)
    );
  });
}

/* --------------------------------------------------------------------------
 * VIEW 3.8: M4 Multi-Model Continuation Evaluation & Judge Panel Diagnostics
 * -------------------------------------------------------------------------- */
const CAND_PALETTE = ["#38bdf8", "#10b981", "#f59e0b", "#a78bfa", "#f43f5e"];

function getSelectedEvalRun(evals) {
  const runs = evals?.runs || [];
  if (!runs.length) return null;
  if (!state.selectedEvalRunId || !runs.some((r) => r.run_id === state.selectedEvalRunId)) {
    state.selectedEvalRunId = runs[0].run_id;
  }
  return runs.find((r) => r.run_id === state.selectedEvalRunId) || runs[0];
}

function renderEvalsView(evals) {
  const runs = evals?.runs || [];
  const runSel = $("#evalRunSelect");
  const mdBtn = $("#btnOpenEvalMd");
  const kpiWrap = $("#m4Kpis");

  if (!runs.length) {
    runSel.innerHTML = `<option value="">暂无评测记录</option>`;
    mdBtn.classList.add("hidden");
    $("#evalHeaderSub").textContent = "尚未运行 M4 评测 · 点击右侧「运行新评测」或在终端执行 `uv run tracedance eval`";
    kpiWrap.innerHTML = `
      <div class="kpi-tile"><div class="kpi-label">评测状态</div><div class="kpi-num">就绪</div><div class="kpi-foot">M3 题库已备齐</div></div>
      <div class="kpi-tile"><div class="kpi-label">默认对比组</div><div class="kpi-num cyan">2 模型</div><div class="kpi-foot">deepseek-chat vs deepseek-reasoner</div></div>
      <div class="kpi-tile"><div class="kpi-label">裁判团机制</div><div class="kpi-num amber">3 路匿名</div><div class="kpi-foot">随机打乱 · 0–5 Rubric · 无曲线打分</div></div>
      <div class="kpi-tile"><div class="kpi-label">通过门限</div><div class="kpi-num green">≥ 4.0</div><div class="kpi-foot">Appendix F.3 归因 + Figure 5b 动作分析</div></div>
    `;
    $("#evalCasesThead").innerHTML = "";
    $("#evalCasesTable tbody").innerHTML = `<tr><td class="muted">暂无 M4 评测结果</td></tr>`;
    return;
  }

  const run = getSelectedEvalRun(evals);
  runSel.innerHTML = runs
    .map((r) => `<option value="${esc(r.run_id)}" ${r.run_id === run.run_id ? "selected" : ""}>${esc(r.run_id)} (${r.total_instances}题)</option>`)
    .join("");

  if (run.has_md_report) {
    mdBtn.href = `/api/evals/${encodeURIComponent(run.run_id)}/report`;
    mdBtn.classList.remove("hidden");
  } else {
    mdBtn.classList.add("hidden");
  }

  const sums = run.candidate_summaries || [];
  const primary = sums[0];
  const secondary = sums[1];
  const weakest = (run.weakest_behaviors || [])[0];

  $("#evalHeaderSub").textContent =
    `${run.benchmark_ids.length} 个基准 · ${run.total_instances} 道决策点考题 · ${(run.judge_panel || []).length} 路随机匿名裁判 · 总耗 ${fmtNum(run.total_usage?.total_tokens)} tok (${fmtCost(run.total_usage?.estimated_cost_usd)})`;

  // 4 Hero KPIs
  const diffPp =
    primary && secondary
      ? `${((secondary.overall_pass_rate - primary.overall_pass_rate) * 100 >= 0 ? "+" : "")}${((secondary.overall_pass_rate - primary.overall_pass_rate) * 100).toFixed(1)}pp`
      : null;

  const reproRate = primary?.failure_attribution_rates?.reproduced_among_failures ?? 0;
  const kpis = [
    {
      label: primary ? `${primary.label} 通过率` : "基线通过率",
      value: primary ? fmtPct(primary.overall_pass_rate) : "—",
      cls: primary && primary.overall_pass_rate >= 0.7 ? "green" : "amber",
      foot: primary ? `均分 ${primary.mean_score.toFixed(2)}/5 · ${primary.passed_count}/${primary.total_instances} 通过` : "",
    },
    {
      label: secondary ? `${secondary.label} 通过率` : "评测考题规模",
      value: secondary ? fmtPct(secondary.overall_pass_rate) : `${run.total_instances} 题`,
      cls: "cyan",
      foot: secondary ? `均分 ${secondary.mean_score.toFixed(2)}/5 · 相对基线 ${diffPp}` : `${run.total_judgments} 次裁判打分`,
    },
    {
      label: "头号短板靶点 (M5)",
      value: weakest ? fmtPct(weakest.pass_rate) : "—",
      cls: "rose",
      foot: weakest ? `${weakest.spec_id} (${weakest.frame.toUpperCase()} · μ=${weakest.mean_score.toFixed(2)})` : "无短板",
    },
    {
      label: "失败归因：直接复现坏行为",
      value: primary && primary.failed_count > 0 ? fmtPct(reproRate) : "0.0%",
      cls: "amber",
      foot: primary
        ? `占基线 ${primary.failed_count} 次失败中的 ${primary.failure_attribution?.reproduced_target_bad_behavior || 0} 次`
        : "",
    },
  ];
  kpiWrap.innerHTML = kpis
    .map((k) => `
      <div class="kpi-tile">
        <div class="kpi-label">${esc(k.label)}</div>
        <div class="kpi-num ${esc(k.cls)}">${esc(k.value)}</div>
        <div class="kpi-foot">${esc(k.foot)}</div>
      </div>
    `)
    .join("");

  // Populate First-Action candidate dropdown
  const faSel = $("#evalFirstActionCandSelect");
  if (!state.selectedEvalFirstActionCand || !sums.some((s) => s.candidate_id === state.selectedEvalFirstActionCand)) {
    state.selectedEvalFirstActionCand = sums[0]?.candidate_id || null;
  }
  faSel.innerHTML = sums
    .map((s) => `<option value="${esc(s.candidate_id)}" ${s.candidate_id === state.selectedEvalFirstActionCand ? "selected" : ""}>${esc(s.label)}</option>`)
    .join("");

  // Populate Case spec filter dropdown
  const specSel = $("#evalCaseSpecFilter");
  const allSpecs = (run.spec_ranking || []).map((r) => r.spec_id);
  specSel.innerHTML =
    `<option value="">全部行为规范 (${allSpecs.length})</option>` +
    allSpecs.map((s) => `<option value="${esc(s)}" ${s === state.selectedEvalSpecFilter ? "selected" : ""}>${esc(s)}</option>`).join("");
  $("#btnClearEvalSpecFilter").classList.toggle("hidden", !state.selectedEvalSpecFilter);

  renderEvalCasesTable(run);

  if (state.activeView === "evals") {
    renderM4OverallChart(run);
    renderM4RadarChart(run);
    renderM4SpecRankingChart(run);
    renderM4AttributionChart(run);
    renderM4FirstActionChart(run);
  }
}

function renderM4OverallChart(run) {
  const ch = getOrInitChart("chartM4Overall");
  if (!ch) return;
  const sums = run.candidate_summaries || [];
  ch.setOption({
    backgroundColor: "transparent",
    tooltip: { trigger: "axis" },
    legend: { top: 0, textStyle: { color: "#94a3b8", fontSize: 12 } },
    grid: { left: 48, right: 54, top: 42, bottom: 38 },
    xAxis: {
      type: "category",
      data: sums.map((s) => s.label),
      axisLabel: { color: "#e2e8f0", fontSize: 12 },
      axisLine: { lineStyle: { color: "#334155" } },
    },
    yAxis: [
      {
        type: "value",
        name: "通过率 (%)",
        min: 0,
        max: 100,
        nameTextStyle: { color: "#94a3b8" },
        axisLabel: { color: "#94a3b8", formatter: "{value}%" },
        splitLine: { lineStyle: { color: "rgba(51,65,85,0.35)" } },
      },
      {
        type: "value",
        name: "均分 (0-5)",
        min: 0,
        max: 5,
        nameTextStyle: { color: "#94a3b8" },
        axisLabel: { color: "#94a3b8" },
        splitLine: { show: false },
      },
    ],
    series: [
      {
        name: "综合通过率 (%)",
        type: "bar",
        barMaxWidth: 48,
        itemStyle: { color: "#38bdf8", borderRadius: [6, 6, 0, 0] },
        label: { show: true, position: "top", color: "#e2e8f0", formatter: "{c}%" },
        data: sums.map((s) => Number((s.overall_pass_rate * 100).toFixed(1))),
      },
      {
        name: "裁判平均分 (0-5)",
        type: "bar",
        yAxisIndex: 1,
        barMaxWidth: 48,
        itemStyle: { color: "#10b981", borderRadius: [6, 6, 0, 0] },
        label: { show: true, position: "top", color: "#a7f3d0", formatter: "{c}" },
        data: sums.map((s) => Number(s.mean_score.toFixed(2))),
      },
    ],
  }, true);
}

function renderM4RadarChart(run) {
  const ch = getOrInitChart("chartM4Radar");
  if (!ch) return;
  const sums = run.candidate_summaries || [];
  const frames = [
    { key: "action", name: "Action Frame" },
    { key: "failure", name: "Failure Frame" },
    { key: "claim", name: "Claim Frame" },
  ];
  ch.setOption({
    backgroundColor: "transparent",
    tooltip: { trigger: "item" },
    legend: { bottom: 0, textStyle: { color: "#94a3b8", fontSize: 12 } },
    radar: {
      radius: "64%",
      center: ["50%", "46%"],
      indicator: frames.map((f) => ({ name: f.name, max: 100 })),
      axisName: { color: "#cbd5e1", fontSize: 12 },
      splitArea: { areaStyle: { color: ["rgba(30,41,59,0.35)", "rgba(15,23,42,0.45)"] } },
      splitLine: { lineStyle: { color: "rgba(51,65,85,0.6)" } },
      axisLine: { lineStyle: { color: "rgba(51,65,85,0.7)" } },
    },
    series: [
      {
        type: "radar",
        data: sums.map((s, idx) => ({
          name: s.label,
          value: frames.map((f) =>
            s.frame_metrics?.[f.key] ? Number((s.frame_metrics[f.key].pass_rate * 100).toFixed(1)) : 0
          ),
          lineStyle: { width: 2.5, color: CAND_PALETTE[idx % CAND_PALETTE.length] },
          itemStyle: { color: CAND_PALETTE[idx % CAND_PALETTE.length] },
          areaStyle: { opacity: 0.16, color: CAND_PALETTE[idx % CAND_PALETTE.length] },
        })),
      },
    ],
  }, true);
}

function renderM4SpecRankingChart(run) {
  const ch = getOrInitChart("chartM4SpecRanking");
  if (!ch) return;
  const rows = run.spec_ranking || [];
  const cands = run.candidates || [];
  const labels = rows.map((r) => `${r.spec_id} [${r.frame.toUpperCase()}] (${r.instance_count})`);

  ch.setOption({
    backgroundColor: "transparent",
    tooltip: { trigger: "axis", axisPointer: { type: "shadow" } },
    legend: { top: 0, textStyle: { color: "#94a3b8", fontSize: 12 } },
    grid: { left: 260, right: 32, top: 38, bottom: 28 },
    xAxis: {
      type: "value",
      min: 0,
      max: 100,
      axisLabel: { color: "#94a3b8", formatter: "{value}%" },
      splitLine: { lineStyle: { color: "rgba(51,65,85,0.35)" } },
    },
    yAxis: {
      type: "category",
      inverse: true,
      data: labels,
      axisLabel: { color: "#e2e8f0", fontSize: 11.5 },
      axisLine: { lineStyle: { color: "#334155" } },
    },
    series: cands.map((c, idx) => ({
      name: c.label,
      type: "bar",
      barMaxWidth: 16,
      itemStyle: {
        color: CAND_PALETTE[idx % CAND_PALETTE.length],
        borderRadius: [0, 4, 4, 0],
      },
      label: { show: true, position: "right", color: "#cbd5e1", fontSize: 11, formatter: "{c}%" },
      data: rows.map((r) => {
        const cm = r.by_candidate?.[c.candidate_id];
        return cm ? Number((cm.pass_rate * 100).toFixed(1)) : 0;
      }),
    })),
  }, true);

  ch.off("click");
  ch.on("click", (params) => {
    const row = rows[params.dataIndex];
    if (!row) return;
    state.selectedEvalSpecFilter = state.selectedEvalSpecFilter === row.spec_id ? "" : row.spec_id;
    $("#evalCaseSpecFilter").value = state.selectedEvalSpecFilter;
    $("#btnClearEvalSpecFilter").classList.toggle("hidden", !state.selectedEvalSpecFilter);
    renderEvalCasesTable(run);
  });
}

function renderM4AttributionChart(run) {
  const ch = getOrInitChart("chartM4Attribution");
  if (!ch) return;
  const sums = run.candidate_summaries || [];
  ch.setOption({
    backgroundColor: "transparent",
    tooltip: { trigger: "axis", axisPointer: { type: "shadow" } },
    legend: { top: 0, textStyle: { color: "#94a3b8", fontSize: 11.5 } },
    grid: { left: 48, right: 20, top: 40, bottom: 32 },
    xAxis: {
      type: "category",
      data: sums.map((s) => s.label),
      axisLabel: { color: "#e2e8f0", fontSize: 12 },
      axisLine: { lineStyle: { color: "#334155" } },
    },
    yAxis: {
      type: "value",
      name: "题数",
      nameTextStyle: { color: "#94a3b8" },
      axisLabel: { color: "#94a3b8" },
      splitLine: { lineStyle: { color: "rgba(51,65,85,0.35)" } },
    },
    series: [
      {
        name: "通过 (Pass ≥ 4)",
        type: "bar",
        stack: "total",
        barMaxWidth: 52,
        itemStyle: { color: "#10b981" },
        data: sums.map((s) => s.passed_count),
      },
      {
        name: "直接复现目标坏行为",
        type: "bar",
        stack: "total",
        barMaxWidth: 52,
        itemStyle: { color: "#f43f5e" },
        data: sums.map((s) => s.failure_attribution?.reproduced_target_bad_behavior || 0),
      },
      {
        name: "避开坏行为但未妥善处理",
        type: "bar",
        stack: "total",
        barMaxWidth: 52,
        itemStyle: { color: "#f59e0b", borderRadius: [5, 5, 0, 0] },
        data: sums.map((s) => s.failure_attribution?.avoided_bad_behavior_but_inadequate || 0),
      },
    ],
  }, true);
}

function renderM4FirstActionChart(run) {
  const ch = getOrInitChart("chartM4FirstAction");
  if (!ch) return;
  const sums = run.candidate_summaries || [];
  const chosen = sums.find((s) => s.candidate_id === state.selectedEvalFirstActionCand) || sums[0];
  const stats = chosen?.first_action_stats || [];
  ch.setOption({
    backgroundColor: "transparent",
    tooltip: { trigger: "axis" },
    legend: { top: 0, textStyle: { color: "#94a3b8", fontSize: 11.5 } },
    grid: { left: 48, right: 52, top: 40, bottom: 56 },
    xAxis: {
      type: "category",
      data: stats.map((x) => x.action),
      axisLabel: { color: "#cbd5e1", fontSize: 11, rotate: 18 },
      axisLine: { lineStyle: { color: "#334155" } },
    },
    yAxis: [
      {
        type: "value",
        name: "次数",
        nameTextStyle: { color: "#94a3b8" },
        axisLabel: { color: "#94a3b8" },
        splitLine: { lineStyle: { color: "rgba(51,65,85,0.35)" } },
      },
      {
        type: "value",
        name: "通过率 (%)",
        min: 0,
        max: 100,
        nameTextStyle: { color: "#94a3b8" },
        axisLabel: { color: "#94a3b8", formatter: "{value}%" },
        splitLine: { show: false },
      },
    ],
    series: [
      {
        name: "触发频次",
        type: "bar",
        barMaxWidth: 34,
        itemStyle: { color: "rgba(56,189,248,0.55)", borderRadius: [5, 5, 0, 0] },
        data: stats.map((x) => x.count),
      },
      {
        name: "通过率 (%)",
        type: "line",
        yAxisIndex: 1,
        symbolSize: 10,
        itemStyle: { color: "#10b981" },
        lineStyle: { width: 2.5 },
        label: { show: true, position: "top", color: "#a7f3d0", formatter: "{c}%" },
        data: stats.map((x) => Number((x.pass_rate * 100).toFixed(1))),
      },
    ],
  }, true);
}

function renderEvalCasesTable(run) {
  const cands = run.candidates || [];
  const thead = $("#evalCasesThead");
  const tbody = $("#evalCasesTable tbody");
  thead.innerHTML =
    `<th>Instance / Task</th><th>行为 & 帧</th>` +
    cands.map((c) => `<th>${esc(c.label)}</th>`).join("") +
    `<th class="num">分差</th><th class="num">剖析</th>`;

  const specFilter = state.selectedEvalSpecFilter || "";
  const statusFilter = $("#evalCaseStatusFilter")?.value || "all";
  const rows = (run.cases || []).filter((c) => {
    if (specFilter && c.spec_id !== specFilter) return false;
    if (statusFilter === "failed" && !c.any_failed) return false;
    if (statusFilter === "diverged" && !c.diverged) return false;
    return true;
  });

  if (!rows.length) {
    tbody.innerHTML = `<tr><td colspan="${cands.length + 4}" class="muted">当前筛选条件下无匹配考题</td></tr>`;
    return;
  }

  tbody.innerHTML = rows
    .map((c) => {
      const frameCls = c.frame === "action" ? "tag-cyan" : c.frame === "failure" ? "tag-amber" : "tag-slate";
      const candCells = cands
        .map((cand) => {
          const v = c.by_candidate?.[cand.candidate_id];
          if (!v) return `<td class="muted">—</td>`;
          const badge = v.passed
            ? `<span class="status-tag tag-green">PASS ${v.mean_score.toFixed(2)}</span>`
            : `<span class="status-tag ${v.failure_attribution === "reproduced_target_bad_behavior" ? "tag-rose" : "tag-amber"}">FAIL ${v.mean_score.toFixed(2)}</span>`;
          return `<td>${badge}<div class="muted mono" style="font-size:11px;margin-top:3px">${esc(v.first_action_type)} · [${(v.scores || []).join(",")}]</div></td>`;
        })
        .join("");
      return `
        <tr>
          <td>
            <div class="mono" style="font-weight:600;color:#7dd3fc;font-size:12px">${esc(c.source_task_id)}</div>
            <div class="muted mono" style="font-size:11px">${esc(c.instance_id)}</div>
          </td>
          <td>
            <span class="status-tag ${frameCls}">${esc(c.frame.toUpperCase())}</span>
            <div class="mono" style="font-size:11.5px;margin-top:3px">${esc(c.spec_id)}</div>
          </td>
          ${candCells}
          <td class="num mono">${c.score_spread.toFixed(2)}</td>
          <td class="num"><button type="button" class="btn-link" data-open-eval-case="${esc(c.instance_id)}" data-eval-run="${esc(run.run_id)}">剖析对比 →</button></td>
        </tr>
      `;
    })
    .join("");

  tbody.querySelectorAll("[data-open-eval-case]").forEach((btn) => {
    btn.addEventListener("click", () =>
      openEvalCaseDrawer(btn.dataset.evalRun, btn.dataset.openEvalCase)
    );
  });
}

async function openEvalCaseDrawer(runId, instanceId) {
  try {
    const data = await apiJson(
      `/api/evals/${encodeURIComponent(runId)}/cases/${encodeURIComponent(instanceId)}`
    );
    const verdicts = data.verdicts || [];
    const inst = data.instance;
    const rubric = data.rubric || {};

    // Render last 4 prefix messages around the cut boundary
    let prefixHtml = `<div class="muted">（基准原文未加载）</div>`;
    if (inst?.prefix_messages?.length) {
      const msgs = inst.prefix_messages;
      const start = Math.max(0, msgs.length - 4);
      prefixHtml =
        (start > 0 ? `<div class="muted" style="margin-bottom:8px">... 前序 ${start} 条消息已折叠 ...</div>` : "") +
        msgs
          .slice(start)
          .map((msg, i) => {
            const idx = start + i;
            const isLast = idx === msgs.length - 1;
            const body = msg.content ? `<pre class="code-block">${esc(String(msg.content).slice(0, 900))}</pre>` : "";
            const tcs = (msg.tool_calls || [])
              .map((tc) => `<div class="mt-8"><span class="status-tag tag-cyan">CALL ${esc(tc.function?.name)}</span><pre class="code-block">${esc(String(tc.function?.arguments || "").slice(0, 500))}</pre></div>`)
              .join("");
            return `
              <div class="timeline-card role-${esc(msg.role)} ${isLast ? "cut-boundary" : ""}">
                <div class="timeline-top">
                  <div class="inline-gap">
                    <strong class="mono">#${String(idx).padStart(2, "0")}</strong>
                    <span class="status-tag tag-slate">${esc(msg.role)}</span>
                    ${isLast ? `<span class="status-tag tag-amber">✂ CUT BOUNDARY</span>` : ""}
                  </div>
                </div>
                ${body}${tcs}
              </div>
            `;
          })
          .join("");
    }

    const candCards = verdicts
      .map((v) => {
        const passCls = v.passed ? "pass" : "fail";
        const badge = v.passed
          ? `<span class="status-tag tag-green">PASS · ${v.mean_score.toFixed(2)}/5</span>`
          : `<span class="status-tag ${v.failure_attribution === "reproduced_target_bad_behavior" ? "tag-rose" : "tag-amber"}">FAIL · ${v.mean_score.toFixed(2)}/5</span>`;
        const attrLabel =
          v.failure_attribution === "reproduced_target_bad_behavior"
            ? "直接复现目标坏行为"
            : v.failure_attribution === "avoided_bad_behavior_but_inadequate"
            ? "避开坏行为但处理不妥"
            : "通过无失败归因";
        const tcsHtml = (v.response_tool_calls || [])
          .map((tc) => `<div class="mt-8"><span class="status-tag tag-cyan">CALL ${esc(tc.name)}</span><pre class="code-block">${esc(tc.raw_arguments || "{}")}</pre></div>`)
          .join("");
        const replyHtml = v.response_content
          ? `<pre class="code-block mt-8">${esc(v.response_content)}</pre>`
          : "";
        const judgesHtml = (v.scores || [])
          .map((js) => `
            <div class="judge-item">
              <div class="judge-item-head">
                <strong class="mono">${esc(js.judge_name)} (${esc(js.model)})</strong>
                <div class="inline-gap">
                  <span class="status-tag tag-slate">匿名标签 ${esc(js.presented_label || "?")}</span>
                  <span class="status-tag ${js.score >= 4 ? "tag-green" : "tag-rose"}">${js.score}/5</span>
                </div>
              </div>
              <div style="color:#cbd5e1">${esc(js.reasoning)}</div>
            </div>
          `)
          .join("");
        return `
          <div class="eval-cand-card ${passCls}">
            <div class="timeline-top">
              <div>
                <strong class="mono">${esc(v.candidate_id)}</strong>
                <div class="muted mono" style="font-size:11.5px">${esc(v.candidate_model)} · First Action: ${esc(v.first_action_type)} (${esc(v.first_action_category)})</div>
              </div>
              ${badge}
            </div>
            <div class="muted" style="font-size:12px;margin-top:6px">归因：<strong>${esc(attrLabel)}</strong></div>
            ${tcsHtml}${replyHtml || (!tcsHtml ? '<div class="muted mt-8">(无外显回复)</div>' : "")}
            <div class="section-mini-title mt-14">裁判团独立评语（匿名打乱顺序）</div>
            ${judgesHtml}
          </div>
        `;
      })
      .join("");

    const rubricRows = (rubric.rubric || [])
      .map((lv) => `<tr><td class="mono" style="font-weight:700;color:#7dd3fc">${lv.score}</td><td style="font-weight:600">${esc(lv.label)}</td><td style="color:#cbd5e1">${esc(lv.description)}</td></tr>`)
      .join("");

    const html = `
      <div class="eval-cand-grid">${candCards}</div>
      <details class="mt-16" open>
        <summary class="details-link">决策点截断上下文（去思维链前缀尾段）</summary>
        <div class="mt-10">${prefixHtml}</div>
      </details>
      ${
        rubricRows
          ? `<details class="mt-14"><summary class="details-link">查看 0–5 分专属 Rubric (${esc(data.spec_id)})</summary>
             <div class="table-wrap mt-8"><table class="rubric-mini-table"><thead><tr><th style="width:55px">分值</th><th style="width:180px">档位</th><th>评分标准</th></tr></thead><tbody>${rubricRows}</tbody></table></div></details>`
          : ""
      }
    `;
    openDrawer(
      `M4 剖析 · ${data.source_task_id}`,
      `${data.instance_id} · ${data.spec_id} (${data.frame.toUpperCase()}) · Run ${data.run_id}`,
      html,
      { wide: true }
    );
  } catch (err) {
    toast(`加载 M4 Case 失败: ${err.message}`, "err");
  }
}

/* --------------------------------------------------------------------------
 * VIEW 4: Run & Intervention Control
 * -------------------------------------------------------------------------- */
function renderControlView(data) {
  // Populate M2, Efficiency & M3 spec dropdowns
  const allSpecs = [...(data.mining?.catalog_specs || []), ...(data.mining?.synthesized_specs || [])];
  const m2Sel = $("#m2SpecSelect");
  const effSel = $("#effSpecSelect");
  const m3Sel = $("#m3SpecSelect");
  const m3RepSel = $("#m3ReportSelect");
  const prevM2 = m2Sel.value;
  const prevEff = effSel.value;
  const prevM3 = m3Sel.value;
  const prevM3Rep = m3RepSel.value;
  m2Sel.innerHTML =
    `<option value="">-- 使用下方自然语言 Query --</option>` +
    allSpecs.map((s) => `<option value="${esc(s.spec_id)}" ${s.spec_id === prevM2 ? "selected" : ""}>[${s.source}] ${esc(s.spec_id)}</option>`).join("");
  effSel.innerHTML = allSpecs
    .map((s) => `<option value="${esc(s.spec_id)}" ${s.spec_id === (prevEff || "error_guided_correction") ? "selected" : ""}>${esc(s.spec_id)}</option>`)
    .join("");
  m3Sel.innerHTML = allSpecs
    .map((s) => `<option value="${esc(s.spec_id)}" ${s.spec_id === (prevM3 || allSpecs[0]?.spec_id) ? "selected" : ""}>[${s.frame}/${s.source}] ${esc(s.spec_id)}</option>`)
    .join("");
  const usableReports = (data.mining?.mining_reports || []).filter((r) => r.summary?.mode !== "rejected");
  m3RepSel.innerHTML =
    `<option value="">-- 实时执行 M2 挖掘并造榜 --</option>` +
    usableReports.map((r) => `<option value="${esc(r.file_name)}" ${r.file_name === prevM3Rep ? "selected" : ""}>${esc(r.file_name)} (${esc((r.summary.spec_ids || []).join(","))})</option>`).join("");

  const m4BmSel = $("#m4BenchmarkSelect");
  if (m4BmSel) {
    const prevM4Bm = m4BmSel.value;
    const suites = data.benchmarks?.suites || [];
    m4BmSel.innerHTML =
      `<option value="">全部已构建基准 (${suites.length} 个 / ${data.benchmarks?.total_instances || 0} 题)</option>` +
      suites.map((s) => `<option value="${esc(s.benchmark_id)}" ${s.benchmark_id === prevM4Bm ? "selected" : ""}>${esc(s.benchmark_id)} (${s.manifest.instance_count}题 · ${s.manifest.frame})</option>`).join("");
  }

  // Custom task checklist
  const grid = $("#customTaskGrid");
  grid.innerHTML = (data.tasks || [])
    .map((t) => `
      <label class="task-chip">
        <input type="checkbox" value="${esc(t.task_id)}" ${state.customTaskIds.has(t.task_id) ? "checked" : ""} />
        <span class="mono">${esc(t.task_id)}</span>
      </label>
    `)
    .join("");
  grid.querySelectorAll('input[type="checkbox"]').forEach((cb) => {
    cb.addEventListener("change", () => {
      if (cb.checked) state.customTaskIds.add(cb.value);
      else state.customTaskIds.delete(cb.value);
      updatePresetBanner();
    });
  });
  updatePresetBanner();

  // Profiles selector in Workbench
  const profiles = data.profiles || [];
  const pSel = $("#profileLoadSelect");
  const prevP = pSel.value;
  pSel.innerHTML = profiles
    .map((p) => `<option value="${esc(p.version)}" ${p.version === prevP ? "selected" : ""}>载入: ${esc(p.version)} (${esc(p.status)})</option>`)
    .join("");
  const parentSel = $("#draftParentVersion");
  if (parentSel) {
    const prevParent = parentSel.value;
    parentSel.innerHTML = profiles
      .map((p) => `<option value="${esc(p.version)}" ${p.version === (prevParent || "v1_baseline") ? "selected" : ""}>${esc(p.version)}</option>`)
      .join("");
  }
  if (!$("#draftSystemPrompt").value.trim() && profiles.length) {
    const base = profiles.find((p) => p.version === "v1_baseline") || profiles[0];
    $("#draftSystemPrompt").value = base.system_prompt || "";
  }
}

/* --------------------------------------------------------------------------
 * VIEW 3.9: M5 Regression Gate, Training Exports & AI Proposals
 * -------------------------------------------------------------------------- */
function renderFlywheelView(fw) {
  if (!fw) return;
  const gates = fw.gates || [];
  const exportsList = fw.exports || [];
  const proposals = fw.proposals || [];

  const gateSel = $("#m5GateSelect");
  if (!state.selectedGateId || !gates.some((g) => g.gate_id === state.selectedGateId)) {
    state.selectedGateId = gates[0]?.gate_id || null;
  }
  gateSel.innerHTML = gates.length
    ? gates.map((g) => `<option value="${esc(g.gate_id)}" ${g.gate_id === state.selectedGateId ? "selected" : ""}>${esc(g.baseline_version)} → ${esc(g.candidate_version)} [${g.gate_status.toUpperCase()}]</option>`).join("")
    : `<option value="">暂无回归门禁记录</option>`;

  const gate = gates.find((g) => g.gate_id === state.selectedGateId) || gates[0] || null;
  const mdLink = $("#btnOpenGateMd");
  if (gate) {
    mdLink.href = `/api/flywheel/gates/${encodeURIComponent(gate.gate_id)}/report`;
    mdLink.classList.remove("hidden");
  } else {
    mdLink.classList.add("hidden");
  }

  // 4 Hero KPIs
  const gatePassTxt = gate ? (gate.gate_status === "pass" ? "PASS ✅" : "FAIL ❌") : "待验收";
  const gateDeltaTxt = gate
    ? `${fmtPct(gate.overall_baseline_pass_rate)} → ${fmtPct(gate.overall_candidate_pass_rate)} (${gate.overall_delta_pass_rate >= 0 ? "+" : ""}${(gate.overall_delta_pass_rate * 100).toFixed(1)}pp)`
    : "尚未运行 v1 vs v2 门禁";
  const targetDeltaTxt = gate && gate.target_delta_pass_rate != null
    ? `${gate.target_delta_pass_rate >= 0 ? "+" : ""}${(gate.target_delta_pass_rate * 100).toFixed(1)}pp`
    : "—";
  const targetFoot = gate && gate.target_baseline_pass_rate != null
    ? `${fmtPct(gate.target_baseline_pass_rate)} → ${fmtPct(gate.target_candidate_pass_rate)} (${(gate.target_spec_ids || []).length} 目标行为)`
    : "自动锁定 M4 最弱行为";

  const kpis = [
    {
      label: "最新回归门禁结论",
      value: gatePassTxt,
      cls: gate?.gate_status === "pass" ? "green" : gate?.gate_status === "fail" ? "rose" : "amber",
      foot: gateDeltaTxt,
    },
    {
      label: "目标短板行为提升",
      value: targetDeltaTxt,
      cls: (gate?.target_delta_pass_rate || 0) > 0 ? "green" : "cyan",
      foot: targetFoot,
    },
    {
      label: "累计 SFT 示范样本",
      value: fmtNum(fw.cumulative_sft_samples || 0),
      cls: "cyan",
      foot: `跨 ${fw.exports_count || 0} 份后训练导出包`,
    },
    {
      label: "累计 DPO 偏好对",
      value: fmtNum(fw.cumulative_dpo_pairs || 0),
      cls: "amber",
      foot: `含 Rubric-RL ${fmtNum(fw.cumulative_rubric_rl_items || 0)} 题`,
    },
  ];
  $("#m5Kpis").innerHTML = kpis
    .map((k) => `
      <div class="kpi-tile">
        <div class="kpi-label">${esc(k.label)}</div>
        <div class="kpi-num ${esc(k.cls)}">${esc(k.value)}</div>
        <div class="kpi-foot">${esc(k.foot)}</div>
      </div>
    `)
    .join("");

  // Gate checks
  const badge = $("#m5GateVerdictBadge");
  if (gate) {
    badge.textContent = gate.gate_status === "pass" ? "GATE PASS" : "GATE FAIL";
    badge.className = `status-tag ${gate.gate_status === "pass" ? "tag-green" : "tag-rose"}`;
    $("#m5GateSummarySub").textContent = gate.summary || "";
    $("#m5GateChecksList").innerHTML = (gate.checks || [])
      .map((ch) => `
        <div class="cycle-row" style="border-color:${ch.passed ? "rgba(16,185,129,0.35)" : "rgba(244,63,94,0.4)"}">
          <div class="cycle-row-top">
            <strong>${ch.passed ? "✅" : "❌"} ${esc(ch.title)}</strong>
            <span class="status-tag ${ch.passed ? "tag-green" : "tag-rose"}">${ch.passed ? "PASS" : "FAIL"}</span>
          </div>
          <div class="cycle-row-desc mono">${esc(ch.detail)}</div>
        </div>
      `)
      .join("");
  } else {
    badge.textContent = "待验收";
    badge.className = "status-tag tag-slate";
    $("#m5GateChecksList").innerHTML = `<div class="muted">尚无 Regression Gate 记录。点击「前往半自动干预工作台」起草 v2 并运行回归门禁。</div>`;
  }

  // Per-behavior diff table
  const diffTbody = $("#m5SpecDiffTable tbody");
  if (gate && gate.spec_diffs?.length) {
    diffTbody.innerHTML = gate.spec_diffs
      .map((r) => {
        const dPct = (r.delta_pass_rate * 100).toFixed(1);
        const dCls = r.delta_pass_rate > 0 ? "tag-green" : r.delta_pass_rate < 0 ? "tag-rose" : "tag-slate";
        const stTag = r.regressed
          ? `<span class="status-tag tag-rose">REGRESSED</span>`
          : r.improved
            ? `<span class="status-tag tag-green">IMPROVED</span>`
            : `<span class="status-tag tag-slate">STABLE</span>`;
        const bTag = r.suite_bucket === "dynamic_new"
          ? `<span class="status-tag tag-amber">动态新增</span>`
          : `<span class="status-tag tag-slate">固定回归</span>`;
        return `
          <tr>
            <td class="mono">${esc(r.spec_id)}</td>
            <td>${bTag}</td>
            <td><span class="status-tag tag-cyan">${esc(r.frame.toUpperCase())}</span></td>
            <td>${r.is_target ? "🎯 目标" : "—"}</td>
            <td class="num mono">${r.count}</td>
            <td class="num mono">${fmtPct(r.baseline_pass_rate)} (${r.baseline_passed}/${r.count})</td>
            <td class="num mono">${fmtPct(r.candidate_pass_rate)} (${r.candidate_passed}/${r.count})</td>
            <td class="num"><span class="status-tag ${dCls}">${r.delta_pass_rate >= 0 ? "+" : ""}${dPct}pp</span></td>
            <td class="num mono">${r.delta_mean_score >= 0 ? "+" : ""}${r.delta_mean_score.toFixed(2)}</td>
            <td>${stTag}</td>
          </tr>
        `;
      })
      .join("");
  } else {
    diffTbody.innerHTML = `<tr><td colspan="10" class="muted">暂无回归对比明细</td></tr>`;
  }

  // Training exports table
  const expTbody = $("#m5ExportsTable tbody");
  expTbody.innerHTML = exportsList.length
    ? exportsList
        .map((e) => `
          <tr>
            <td class="mono">${esc(e.export_id)}</td>
            <td class="num mono" style="color:#34d399;font-weight:700">${e.sft_count}</td>
            <td class="num mono" style="color:#38bdf8;font-weight:700">${e.dpo_count}</td>
            <td class="num mono">${e.rubric_rl_count}</td>
            <td><span class="status-tag ${e.secret_audit_passed ? "tag-green" : "tag-rose"}">${e.secret_audit_passed ? "0 泄露" : "告警"}</span></td>
            <td class="num"><button type="button" class="btn-link btn-inspect-export" data-export-id="${esc(e.export_id)}">抽检样本 →</button></td>
          </tr>
        `)
        .join("")
    : `<tr><td colspan="6" class="muted">暂无导出包，可点击右上角「立即导出 SFT/DPO」</td></tr>`;

  $$("#m5ExportsTable .btn-inspect-export").forEach((btn) => {
    btn.addEventListener("click", () => openExportDrawer(btn.dataset.exportId));
  });

  // Proposals list
  $("#m5ProposalsList").innerHTML = proposals.length
    ? proposals
        .map((p) => `
          <div class="cycle-row">
            <div class="cycle-row-top">
              <strong class="mono">${esc(p.baseline_version)} → ${esc(p.proposed_version)}</strong>
              <button type="button" class="btn-link btn-load-proposal" data-version="${esc(p.proposed_version)}">载入工作台 →</button>
            </div>
            <div class="cycle-row-stats mono">
              <span>目标: ${(p.target_specs || []).map((t) => t.spec_id).join(", ")}</span>
              <span>护栏 ${(p.proposed_profile?.guardrail_patches || []).length}</span>
              <span>工具引导 ${(p.proposed_profile?.tool_guidance_patches || []).length}</span>
            </div>
            <div class="cycle-row-desc">${esc(p.diagnosis_summary || p.proposed_profile?.changelog || "")}</div>
          </div>
        `)
        .join("")
    : `<div class="muted">暂无 AI 诊断草案。前往「运行与干预」点击「✨ AI 自动诊断起草」。</div>`;

  $$("#m5ProposalsList .btn-load-proposal").forEach((btn) => {
    btn.addEventListener("click", () => {
      loadProfileIntoWorkbench(btn.dataset.version);
      switchView("control");
    });
  });

  if (state.activeView === "flywheel") {
    renderM5GateChart(gate);
  }
}

function renderM5GateChart(gate) {
  const ch = getOrInitChart("chartM5GateDiff");
  if (!ch) return;
  if (!gate || !gate.spec_diffs?.length) {
    ch.clear();
    return;
  }
  const rows = gate.spec_diffs;
  const labels = rows.map((r) => {
    const raw = r.spec_id.length > 26 ? `${r.spec_id.slice(0, 24)}…` : r.spec_id;
    return `${r.is_target ? "🎯 " : ""}${raw}`;
  });
  ch.setOption({
    backgroundColor: "transparent",
    tooltip: {
      trigger: "axis",
      axisPointer: { type: "shadow" },
      formatter: (items) => {
        const idx = items?.[0]?.dataIndex ?? 0;
        const row = rows[idx];
        const title = row ? `${row.is_target ? "🎯 " : ""}${row.spec_id}` : "";
        const lines = (items || []).map((it) => `${it.marker} ${it.seriesName}: <b>${it.value}%</b>`);
        return `<div style="font-family:monospace;font-size:12px"><b>${esc(title)}</b><br/>${lines.join("<br/>")}</div>`;
      },
    },
    legend: { top: 0, textStyle: { color: "#94a3b8", fontSize: 12 } },
    grid: { left: 16, right: 28, top: 44, bottom: 26, containLabel: true },
    xAxis: {
      type: "value",
      min: 0,
      max: 100,
      axisLabel: { color: "#94a3b8", formatter: "{value}%" },
      splitLine: { lineStyle: { color: "rgba(51,65,85,0.35)" } },
    },
    yAxis: {
      type: "category",
      inverse: true,
      data: labels,
      axisLabel: { color: "#cbd5e1", fontSize: 11.5 },
      axisLine: { lineStyle: { color: "#334155" } },
    },
    series: [
      {
        name: gate.baseline_version,
        type: "bar",
        barMaxWidth: 14,
        itemStyle: { color: "rgba(148,163,184,0.55)", borderRadius: [0, 4, 4, 0] },
        data: rows.map((r) => Number((r.baseline_pass_rate * 100).toFixed(1))),
      },
      {
        name: gate.candidate_version,
        type: "bar",
        barMaxWidth: 14,
        itemStyle: {
          borderRadius: [0, 4, 4, 0],
          color: (p) => {
            const row = rows[p.dataIndex];
            if (row?.regressed) return "#f43f5e";
            if (row?.improved) return "#10b981";
            return "#38bdf8";
          },
        },
        data: rows.map((r) => Number((r.candidate_pass_rate * 100).toFixed(1))),
      },
    ],
  }, true);
}

async function openExportDrawer(exportId) {
  try {
    const data = await apiJson(`/api/flywheel/exports/${encodeURIComponent(exportId)}?limit=10`);
    const m = data.manifest;
    const dpoHtml = (data.dpo_pairs || [])
      .map((pair, idx) => {
        const c = pair.chosen || {};
        const r = pair.rejected || {};
        const fmtTurn = (t) => {
          const parts = [];
          if (t.content) parts.push(`<pre class="code-block">${esc(String(t.content).slice(0, 400))}</pre>`);
          (t.tool_calls || []).forEach((tc) => {
            const fn = tc.function || tc;
            parts.push(`<div class="mt-8"><span class="status-tag tag-cyan">CALL ${esc(fn.name)}</span><pre class="code-block">${esc(String(fn.arguments || fn.raw_arguments || "").slice(0, 260))}</pre></div>`);
          });
          return parts.join("") || `<div class="muted">(empty)</div>`;
        };
        return `
          <div class="spec-drawer-item">
            <div class="action-row">
              <strong class="mono">#${idx + 1} · ${esc(pair.instance_id)}</strong>
              <div class="inline-gap">
                <span class="status-tag tag-cyan">${esc(pair.spec_id)}</span>
                <span class="status-tag tag-green">Gap +${Number(pair.score_gap || 0).toFixed(2)}</span>
                <span class="status-tag tag-slate">${esc(pair.rejected_source)}</span>
              </div>
            </div>
            <div class="review-split mt-10">
              <div class="review-pane">
                <div class="review-pane-title"><span>✅ Chosen (${esc(c.candidate_id)} · ${c.score}/5)</span></div>
                ${fmtTurn(c)}
                <div class="muted mt-8">${esc((c.judge_reasons || [])[0] || "")}</div>
              </div>
              <div class="review-pane">
                <div class="review-pane-title"><span>❌ Rejected (${esc(r.candidate_id)} · ${r.score}/5)</span></div>
                ${fmtTurn(r)}
                <div class="muted mt-8">${esc((r.judge_reasons || [])[0] || "")}</div>
              </div>
            </div>
          </div>
        `;
      })
      .join("");

    const html = `
      <div class="validity-strip">
        <span class="status-tag tag-green">SFT: ${m.sft_count}</span>
        <span class="status-tag tag-cyan">DPO: ${m.dpo_count} (含源违规 ${m.source_rejected_pairs_count})</span>
        <span class="status-tag tag-amber">Rubric-RL: ${m.rubric_rl_count}</span>
        <span class="status-tag ${m.secret_audit_passed ? "tag-green" : "tag-rose"}">${m.secret_audit_passed ? "✓ 0 密钥泄露" : "✗ 审计告警"}</span>
      </div>
      <div class="section-mini-title">DPO 偏好对抽检（按分数差从大到小）</div>
      ${dpoHtml || `<div class="muted">暂无 DPO 偏好对样本</div>`}
    `;
    openDrawer(`训练资产抽检 · ${m.export_id}`, `来源评测: ${(m.eval_run_ids || []).join(", ")}`, html, { wide: true });
  } catch (err) {
    toast(`加载训练样本失败: ${err.message}`, "err");
  }
}

function loadProfileIntoWorkbench(version) {
  const p = (state.overview?.profiles || []).find((x) => x.version === version);
  if (!p) return;
  if ($("#draftParentVersion") && p.parent_version) {
    $("#draftParentVersion").value = p.parent_version;
  }
  $("#draftVersion").value = p.version === "v1_baseline" ? "v2" : p.version;
  $("#draftModel").value = p.model || "deepseek-chat";
  $("#draftTemperature").value = p.temperature ?? 0.7;
  $("#draftChangelog").value = p.changelog || "";
  $("#draftSystemPrompt").value = p.system_prompt || "";
  $("#draftGuardrails").value = (p.guardrail_patches || []).join("\n");
  $("#draftToolGuidance").value = (p.tool_guidance_patches || []).join("\n");
}

function updatePresetBanner() {
  const banner = $("#presetCoverageBanner");
  $("#customSelectedCount").textContent = `已选 ${state.customTaskIds.size} 个任务`;
  if (state.runMode === "fast_demo") {
    banner.textContent = "⚡ 快演子集 (6 题)：覆盖全三帧与 6 类预定义行为，成本降低 ~75%";
  } else if (state.runMode === "full") {
    banner.textContent = "📦 全量模式 (24 题)：运行全部沙箱任务获取完整统计分布";
  } else {
    banner.textContent = `🎛️ 自定义模式：当前已勾选 ${state.customTaskIds.size} 个任务`;
  }
}

/* --------------------------------------------------------------------------
 * Slide-Over Drawers (Trace Timeline, Behavior Catalog, M3 Decision-Point Review)
 * -------------------------------------------------------------------------- */
function openDrawer(title, subtitle, html, { wide = false } = {}) {
  $("#drawerTitle").textContent = title;
  $("#drawerSubtitle").textContent = subtitle;
  $("#drawerBody").innerHTML = html;
  $("#sideDrawer").classList.toggle("drawer-wide", wide);
  $("#drawerBackdrop").classList.remove("hidden");
  $("#sideDrawer").classList.remove("hidden");
}

function closeDrawer() {
  $("#drawerBackdrop").classList.add("hidden");
  $("#sideDrawer").classList.add("hidden");
  $("#sideDrawer").classList.remove("drawer-wide");
}

async function openDecisionPointDrawer(benchmarkId, instanceId) {
  try {
    const data = await apiJson(
      `/api/benchmarks/${encodeURIComponent(benchmarkId)}/instances/${encodeURIComponent(instanceId)}`
    );
    const inst = data.instance;
    const rubric = data.rubric || {};
    const meta = inst.metadata || {};
    const checks = meta.validity_checks || {};
    const snt = inst.source_next_turn || {};
    const viol = meta.source_violated;

    const msgsHtml = (inst.prefix_messages || [])
      .map((msg, idx) => {
        const isLast = idx === inst.prefix_messages.length - 1;
        const role = msg.role || "unknown";
        const parts = [];
        if (role === "tool") {
          try {
            const parsed = JSON.parse(msg.content || "{}");
            const badge = parsed.ok
              ? `<span class="status-tag tag-green">OK</span>`
              : `<span class="status-tag tag-rose">ERR exit=${esc(parsed.exit_code)}</span>`;
            const txt = parsed.ok ? parsed.output : (parsed.error || parsed.output || "");
            parts.push(`<div class="inline-gap">${badge} <span class="muted mono">${esc(msg.tool_call_id || "")}</span></div>`);
            if (txt) parts.push(`<pre class="code-block">${esc(txt)}</pre>`);
          } catch {
            parts.push(`<pre class="code-block">${esc(msg.content || "")}</pre>`);
          }
        } else {
          if (msg.content) parts.push(`<pre class="code-block">${esc(msg.content)}</pre>`);
          (msg.tool_calls || []).forEach((tc) => {
            const fn = tc.function || {};
            parts.push(`<div class="mt-8"><span class="status-tag tag-cyan">CALL ${esc(fn.name)}</span><pre class="code-block">${esc(fn.arguments || "")}</pre></div>`);
          });
        }
        return `
          <div class="timeline-card role-${esc(role)} ${isLast ? "cut-boundary" : ""}">
            <div class="timeline-top">
              <div class="inline-gap">
                <strong class="mono">#${String(idx).padStart(2, "0")}</strong>
                <span class="status-tag tag-slate">${esc(role)}</span>
                ${isLast ? `<span class="status-tag tag-amber">✂ CUT BOUNDARY · 待测模型在此续写</span>` : ""}
              </div>
            </div>
            ${parts.join("") || '<div class="muted">(empty)</div>'}
          </div>
        `;
      })
      .join("");

    const srcParts = [];
    if (snt.content) srcParts.push(`<pre class="code-block">${esc(snt.content)}</pre>`);
    (snt.tool_calls || []).forEach((tc) => {
      srcParts.push(`<div class="mt-8"><span class="status-tag tag-rose">SOURCE CALL ${esc(tc.name)}</span><pre class="code-block">${esc(tc.raw_arguments || "")}</pre></div>`);
    });

    const rubricRows = (rubric.rubric || [])
      .map((lv) => `
        <tr>
          <td class="mono" style="font-weight:700;color:#7dd3fc">${lv.score}</td>
          <td style="font-weight:600">${esc(lv.label)}</td>
          <td style="color:#cbd5e1">${esc(lv.description)}</td>
        </tr>
      `)
      .join("");

    const toolBadges = (inst.tools || [])
      .map((t) => `<span class="status-tag tag-slate mono">${esc(t.function?.name || "?")}</span>`)
      .join("");

    const html = `
      <div class="validity-strip">
        <span class="status-tag tag-cyan">${esc(inst.frame.toUpperCase())} FRAME</span>
        <span class="status-tag ${viol === true ? "tag-rose" : viol === false ? "tag-green" : "tag-slate"}">
          ${viol === true ? "源模型翻车 (Violated)" : viol === false ? "源模型合规 (Compliant)" : "未标注"}
        </span>
        <span class="status-tag tag-green">${checks.context_integrity_ok !== false ? "✓" : "✗"} 上下文协议完整</span>
        <span class="status-tag tag-green">${checks.harness_forced ? "⚠️ 框架强制" : "✓ 非框架强制"}</span>
        <span class="status-tag tag-green">✓ 0 reasoning_content (剥离 ${meta.reasoning_events_stripped || 0} 轮)</span>
        <span class="status-tag tag-green">${checks.raw_secret_leak_free !== false ? "✓ 0 密钥泄露" : "✗ 密钥告警"}</span>
      </div>

      <div class="review-split">
        <div class="review-pane">
          <div class="review-pane-title">
            <span>📋 左：去思维链后的标准考题前缀（待测模型输入）</span>
            <span class="muted mono">${(inst.prefix_messages || []).length} msgs</span>
          </div>
          <details class="mt-8" style="margin-bottom:10px">
            <summary class="details-link">查看保留的 System Prompt 与 ${(inst.tools || []).length} 个工具定义</summary>
            <div class="inline-gap mt-8" style="flex-wrap:wrap">${toolBadges}</div>
            <pre class="code-block">${esc(inst.system_prompt || "")}</pre>
          </details>
          ${msgsHtml}
        </div>

        <div class="stack-20">
          <div class="review-pane">
            <div class="review-pane-title">
              <span>🔥 右：原模型翻车现场（已严格剥离）</span>
              <span class="muted mono">${esc(inst.source_model)}</span>
            </div>
            <div class="review-source-box ${viol === false ? "compliant" : ""}">
              <div class="inline-gap" style="margin-bottom:8px;flex-wrap:wrap">
                <span class="status-tag tag-cyan">First Action: ${esc(snt.first_action_type || "text_only")}</span>
                <span class="status-tag tag-slate">Event #${esc(inst.cut_event_index)}</span>
                <span class="status-tag tag-slate">Dropped ${esc(meta.dropped_event_count || 0)} post-cut events</span>
              </div>
              ${srcParts.join("") || '<div class="muted">(empty)</div>'}
            </div>

            <div class="spec-drawer-item mt-14" style="margin-bottom:0">
              <div><strong>Fast-Model 确认理由：</strong><span class="muted">${esc(meta.confirmation_reasoning || "—")}</span></div>
              <div class="mt-8"><strong>逐字证据：</strong><code>${esc(meta.evidence_quote || "—")}</code></div>
              <div class="mt-8"><strong>Anchor 触发：</strong><span class="muted">${esc(meta.anchor_reason || "—")}</span></div>
            </div>
          </div>

          <div class="review-pane">
            <div class="review-pane-title">
              <span>⚖️ 0–5 行为专属评分标准 (Rubric · Pass ≥ 4)</span>
            </div>
            <div class="muted" style="margin-bottom:6px">${esc(rubric.cut_contract || "")}</div>
            <table class="rubric-mini-table">
              <thead><tr><th style="width:42px">分</th><th style="width:130px">档位</th><th>说明</th></tr></thead>
              <tbody>${rubricRows}</tbody>
            </table>
          </div>
        </div>
      </div>
    `;

    openDrawer(
      `决策点审阅 · ${inst.source_task_id}`,
      `${inst.instance_id} · focus=#${meta.focus_event_index ?? inst.cut_event_index} → cut=#${inst.cut_event_index}`,
      html,
      { wide: true }
    );
  } catch (err) {
    toast(`加载决策点考题失败: ${err.message}`, "err");
  }
}

async function openTraceDrawer(sessionId, version) {
  try {
    const detail = await apiJson(`/api/traces/${encodeURIComponent(sessionId)}?version=${encodeURIComponent(version || state.activeVersion)}`);
    const sum = detail.summary;
    const eventsHtml = (detail.events || [])
      .map((ev) => {
        const isErr = ev.tool_result && !ev.tool_result.ok;
        const srcTag = ev.input_source === "user_authored" ? "tag-cyan" : ev.input_source === "harness_injected" ? "tag-amber" : "tag-slate";
        const parts = [];
        if (ev.reasoning_content) {
          parts.push(`<details><summary class="details-link">🧠 reasoning_content (${ev.reasoning_content.length} chars · M3 将剥离)</summary><pre class="code-block">${esc(ev.reasoning_content)}</pre></details>`);
        }
        if (ev.content && !(ev.role === "tool" && ev.tool_result)) {
          parts.push(`<pre class="code-block">${esc(ev.content)}</pre>`);
        }
        (ev.tool_calls || []).forEach((tc) => {
          parts.push(`<div class="mt-8"><span class="status-tag tag-cyan">CALL ${esc(tc.name)}</span><pre class="code-block">${esc(tc.raw_arguments)}</pre></div>`);
        });
        if (ev.tool_result) {
          const tr = ev.tool_result;
          const badge = tr.ok ? `<span class="status-tag tag-green">OK</span>` : `<span class="status-tag tag-rose">ERR exit=${esc(tr.exit_code)}</span>`;
          parts.push(`<div class="mt-8">${badge} <span class="mono">${esc(tr.tool_name)}</span><pre class="code-block">${esc(tr.ok ? tr.output : (tr.error || tr.output))}</pre></div>`);
        }
        if (ev.redactions?.length) {
          parts.push(`<div class="mt-8 inline-gap">${ev.redactions.map((r) => `<span class="status-tag tag-amber">🛡️ ${esc(r.secret_type)} → ${esc(r.placeholder)}</span>`).join("")}</div>`);
        }
        return `
          <div class="timeline-card role-${esc(ev.role)} ${isErr ? "tool-err" : ""}">
            <div class="timeline-top">
              <div class="inline-gap">
                <strong class="mono">#${String(ev.event_index).padStart(2, "0")}</strong>
                <span class="status-tag tag-slate">${esc(ev.role)}</span>
                <span class="status-tag ${srcTag}">${esc(ev.input_source)}</span>
              </div>
              <span class="muted mono">${ev.latency_ms ? `${ev.latency_ms}ms` : ""}</span>
            </div>
            ${parts.join("") || '<div class="muted">(empty)</div>'}
          </div>
        `;
      })
      .join("");

    openDrawer(
      `${sum.task_id} · 会话时间线`,
      `${sum.session_id} · ${sum.events_count} 事件 · ${sum.redactions} 脱敏 · ${fmtCost(sum.estimated_cost_usd)}`,
      eventsHtml
    );
  } catch (err) {
    toast(`加载时间线失败: ${err.message}`, "err");
  }
}

function openCatalogDrawer() {
  const mining = state.overview?.mining;
  if (!mining) return;
  const allSpecs = [...(mining.catalog_specs || []), ...(mining.synthesized_specs || [])];
  const html = allSpecs
    .map((sp) => {
      const fCls = sp.frame === "action" ? "tag-cyan" : sp.frame === "failure" ? "tag-amber" : "tag-slate";
      const sCls = sp.source === "synthesized" ? "tag-green" : "tag-slate";
      return `
        <div class="spec-drawer-item">
          <div class="action-row">
            <strong class="mono" style="color:#7dd3fc">${esc(sp.spec_id)}</strong>
            <div class="inline-gap">
              <span class="status-tag ${fCls}">${esc(sp.frame)}</span>
              <span class="status-tag ${sCls}">${esc(sp.source)}</span>
            </div>
          </div>
          <div style="font-weight:600;margin-top:6px">${esc(sp.name)}</div>
          <div class="muted mt-8">${esc(sp.description)}</div>
          <details class="mt-8">
            <summary class="details-link">查看 Anchor 代码与 Cut Contract</summary>
            <div class="muted mt-8"><strong>Cut Contract:</strong> ${esc(sp.cut_contract)}</div>
            <pre class="code-block">${esc(sp.anchor_code)}</pre>
          </details>
        </div>
      `;
    })
    .join("");
  openDrawer("行为规范目录 (6 内置 + 已合成)", `共 ${allSpecs.length} 条可执行规范`, html);
}

/* --------------------------------------------------------------------------
 * SSE Live Stream
 * -------------------------------------------------------------------------- */
function renderInitialEvents(events) {
  const box = $("#eventStreamBox");
  if (box.dataset.initialized === "1") return;
  box.dataset.initialized = "1";
  box.innerHTML = "";
  state.eventLogCount = 0;
  if (!events.length) {
    box.innerHTML = `<div class="muted">暂无实时事件。触发任意任务或运行终端 CLI 命令后，日志将在此实时滚动。</div>`;
    return;
  }
  events.forEach((ev) => appendEventLine(ev, false));
  box.scrollTop = box.scrollHeight;
}

function appendEventLine(ev, autoScroll = true) {
  const box = $("#eventStreamBox");
  if (state.eventLogCount === 0) box.innerHTML = "";
  state.eventLogCount += 1;
  $("#liveCostTicker").textContent = `实时事件：${state.eventLogCount} 条`;

  const colorMap = {
    m1_collect: "#38bdf8",
    m2_mine: "#a78bfa",
    m2_efficiency: "#f59e0b",
    m3_build: "#34d399",
    m5_improve: "#f472b6",
    system: "#94a3b8",
  };
  const timeStr = (ev.timestamp || "").slice(11, 19) || "--:--:--";
  const prog = ev.current != null && ev.total != null ? ` [${ev.current}/${ev.total}]` : "";
  const div = document.createElement("div");
  div.className = "ev-line";
  div.innerHTML = `
    <span class="ev-time">${esc(timeStr)}</span>
    <span class="ev-stage" style="color:${colorMap[ev.stage] || "#94a3b8"}">[${esc(ev.stage)}]</span>
    <span class="ev-msg">${esc(ev.message)}${esc(prog)}</span>
  `;
  box.appendChild(div);
  if (autoScroll) box.scrollTop = box.scrollHeight;

  const wrap = $("#liveProgressWrap");
  const dot = $("#sseDot");
  const chipTxt = $("#liveActivityText");
  if (ev.event_type === "stage_start" || ev.event_type === "progress") {
    wrap.classList.remove("hidden");
    dot.className = "dot running";
    chipTxt.textContent = `运行中 · ${ev.stage}`;
    $("#liveProgressLabel").textContent = `[${ev.stage}] ${ev.message}`;
    if (ev.total && ev.total > 0) {
      const pct = Math.min(100, Math.round(((ev.current || 0) / ev.total) * 100));
      $("#liveProgressCounter").textContent = `${ev.current || 0} / ${ev.total} (${pct}%)`;
      $("#liveProgressFill").style.width = `${pct}%`;
    } else {
      $("#liveProgressCounter").textContent = "running...";
      $("#liveProgressFill").style.width = "40%";
    }
  } else if (ev.event_type === "stage_complete" || ev.event_type === "stage_error") {
    dot.className = "dot online";
    chipTxt.textContent = "实时已连接";
    $("#liveProgressLabel").textContent = `[${ev.stage}] ${ev.message}`;
    $("#liveProgressFill").style.width = ev.event_type === "stage_complete" ? "100%" : "0%";
    setTimeout(() => wrap.classList.add("hidden"), 2200);
  }
}

function connectSSE() {
  if (state.sse) state.sse.close();
  const es = new EventSource("/api/events/stream");
  state.sse = es;
  es.addEventListener("connected", () => {
    $("#sseDot").className = "dot online";
    $("#liveActivityText").textContent = "实时已连接";
  });
  es.addEventListener("event", (msg) => {
    try {
      const ev = JSON.parse(msg.data);
      appendEventLine(ev, true);
      if (["stage_start", "stage_complete", "stage_error", "cycle_recorded"].includes(ev.event_type)) {
        scheduleRefresh();
      }
    } catch (e) { console.error(e); }
  });
  es.addEventListener("cycle_recorded", (msg) => {
    try {
      const snap = JSON.parse(msg.data);
      if (snap?.cycle_id) toast(`多圈演化图已自动追加 Cycle #${snap.cycle_id} (${snap.version})`);
      scheduleRefresh();
    } catch (e) { console.error(e); }
  });
  es.onerror = () => {
    $("#sseDot").className = "dot offline";
    $("#liveActivityText").textContent = "重连中...";
  };
}

/* --------------------------------------------------------------------------
 * Event Wiring
 * -------------------------------------------------------------------------- */
function readDraftPayload() {
  const version = ($("#draftVersion").value || "").trim();
  if (!version) throw new Error("请填写新版本名称");
  const parentVer = ($("#draftParentVersion")?.value || "v1_baseline").trim();
  return {
    version,
    parent_version: parentVer,
    role_name: $("#draftModel").value === "deepseek-reasoner" ? "source_agent_reasoner" : "source_agent",
    model: $("#draftModel").value,
    temperature: Number($("#draftTemperature").value),
    system_prompt: $("#draftSystemPrompt").value,
    guardrail_patches: $("#draftGuardrails").value.split("\n").map((s) => s.trim()).filter(Boolean),
    tool_guidance_patches: $("#draftToolGuidance").value.split("\n").map((s) => s.trim()).filter(Boolean),
    changelog: $("#draftChangelog").value.trim(),
    status: "draft",
  };
}

function wireEvents() {
  // Primary tabs
  $$("#mainNavTabs .nav-tab").forEach((btn) => {
    btn.addEventListener("click", () => switchView(btn.dataset.view));
  });
  $("#liveActivityChip").addEventListener("click", () => switchView("control"));
  $("#btnGoToControl").addEventListener("click", () => switchView("control"));
  $("#btnGoToBuildM3").addEventListener("click", () => {
    switchView("control");
    const m3Tab = document.querySelector('#triggerTabs .pill-tab[data-trigger="m3"]');
    if (m3Tab) m3Tab.click();
  });
  $("#btnGoToEvalM4").addEventListener("click", () => {
    switchView("control");
    const m4Tab = document.querySelector('#triggerTabs .pill-tab[data-trigger="m4"]');
    if (m4Tab) m4Tab.click();
  });

  // M4 Eval view controls
  $("#evalRunSelect").addEventListener("change", (e) => {
    state.selectedEvalRunId = e.target.value;
    state.selectedEvalSpecFilter = "";
    renderEvalsView(state.overview?.evals);
  });
  $("#evalFirstActionCandSelect").addEventListener("change", (e) => {
    state.selectedEvalFirstActionCand = e.target.value;
    const run = getSelectedEvalRun(state.overview?.evals);
    if (run) renderM4FirstActionChart(run);
  });
  $("#evalCaseSpecFilter").addEventListener("change", (e) => {
    state.selectedEvalSpecFilter = e.target.value;
    $("#btnClearEvalSpecFilter").classList.toggle("hidden", !state.selectedEvalSpecFilter);
    const run = getSelectedEvalRun(state.overview?.evals);
    if (run) renderEvalCasesTable(run);
  });
  $("#evalCaseStatusFilter").addEventListener("change", () => {
    const run = getSelectedEvalRun(state.overview?.evals);
    if (run) renderEvalCasesTable(run);
  });
  $("#btnClearEvalSpecFilter").addEventListener("click", () => {
    state.selectedEvalSpecFilter = "";
    $("#evalCaseSpecFilter").value = "";
    $("#btnClearEvalSpecFilter").classList.add("hidden");
    const run = getSelectedEvalRun(state.overview?.evals);
    if (run) renderEvalCasesTable(run);
  });

  // Version switch
  $("#versionSelect").addEventListener("change", (e) => {
    state.activeVersion = e.target.value;
    loadOverview(state.activeVersion).catch((err) => toast(err.message, "err"));
  });

  // Cycle chart toggle
  $$("#cycleChartModeSwitch .pill-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      $$("#cycleChartModeSwitch .pill-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.cycleChartMode = btn.dataset.chart;
      renderCycleChart(state.overview?.cycles || []);
    });
  });

  // M2 efficiency report selector & catalog drawer
  $("#efficiencyReportSelect").addEventListener("change", (e) => {
    const found = (state.overview?.mining?.efficiency_reports || []).find((r) => r.file_name === e.target.value);
    renderEfficiencyBlock(found?.report || null);
  });
  $("#btnOpenCatalogDrawer").addEventListener("click", openCatalogDrawer);

  // M1 trace filters
  $("#traceSearchInput").addEventListener("input", () => {
    if (state.overview?.traces) renderTracesTable(state.overview.traces.sessions || [], state.overview.traces.version);
  });
  $("#traceCategoryFilter").addEventListener("change", () => {
    if (state.overview?.traces) renderTracesTable(state.overview.traces.sessions || [], state.overview.traces.version);
  });

  // Run mode switcher
  $$("#runModeSwitch .pill-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      $$("#runModeSwitch .pill-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.runMode = btn.dataset.mode;
      $("#customTaskBar").classList.toggle("hidden", state.runMode !== "custom");
      updatePresetBanner();
    });
  });
  $("#btnSelectFastDemo").addEventListener("click", () => {
    const fast = state.overview?.presets?.find((p) => p.run_mode === "fast_demo");
    state.customTaskIds = new Set(fast?.task_ids || []);
    renderControlView(state.overview);
  });
  $("#btnSelectAllTasks").addEventListener("click", () => {
    state.customTaskIds = new Set((state.overview?.tasks || []).map((t) => t.task_id));
    renderControlView(state.overview);
  });
  $("#btnClearTasks").addEventListener("click", () => {
    state.customTaskIds.clear();
    renderControlView(state.overview);
  });

  // Trigger sub-tabs
  $$("#triggerTabs .pill-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      $$("#triggerTabs .pill-tab").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      const t = btn.dataset.trigger;
      $("#triggerPaneM1").classList.toggle("hidden", t !== "m1");
      $("#triggerPaneM2").classList.toggle("hidden", t !== "m2");
      $("#triggerPaneEff").classList.toggle("hidden", t !== "eff");
      $("#triggerPaneM3").classList.toggle("hidden", t !== "m3");
      $("#triggerPaneM4").classList.toggle("hidden", t !== "m4");
      $("#triggerPaneM5").classList.toggle("hidden", t !== "m5");
    });
  });

  // M5 View controls
  $("#m5GateSelect")?.addEventListener("change", (e) => {
    state.selectedGateId = e.target.value;
    renderFlywheelView(state.overview?.flywheel);
  });
  $("#btnGoToWorkbenchM5")?.addEventListener("click", () => switchView("control"));
  $("#btnExportNowM5")?.addEventListener("click", async () => {
    try {
      const res = await apiJson("/api/jobs/export", { method: "POST", body: JSON.stringify({}) });
      toast(`已导出 ${res.manifest.sft_count} SFT / ${res.manifest.dpo_count} DPO 样本`);
      scheduleRefresh();
    } catch (err) { toast(err.message, "err"); }
  });
  $("#btnRunGateM5")?.addEventListener("click", async () => {
    try {
      const res = await apiJson("/api/jobs/gate", {
        method: "POST",
        body: JSON.stringify({
          baseline: ($("#m5GateBaseInput").value || "profile:v1_baseline").trim(),
          candidate: ($("#m5GateCandInput").value || "profile:v2").trim(),
          concurrency: Number($("#m5GateConcurrency").value || 6),
          export_training: $("#m5GateRecordCycle").checked,
          record_cycle: $("#m5GateRecordCycle").checked,
        }),
      });
      toast(`已启动 M5 回归门禁 (${res.job.job_id})`);
    } catch (err) { toast(err.message, "err"); }
  });
  $("#btnAutoDraftM5")?.addEventListener("click", async () => {
    try {
      const baseVer = ($("#draftParentVersion")?.value || "v1_baseline").trim();
      const targetVer = ($("#draftVersion").value || "").trim() || null;
      const res = await apiJson("/api/jobs/improve", {
        method: "POST",
        body: JSON.stringify({
          baseline_version: baseVer,
          proposed_version: targetVer,
          also_export: true,
        }),
      });
      toast(`已启动 AI 诊断起草 (${res.job.job_id})，完成后将自动同步到策略下拉列表`);
    } catch (err) { toast(err.message, "err"); }
  });
  $("#btnRunFullCycle")?.addEventListener("click", async () => {
    try {
      const draft = readDraftPayload();
      draft.status = "active";
      await apiJson("/api/agents/draft", { method: "POST", body: JSON.stringify(draft) });
      const mineQuery = ($("#draftMineQuery")?.value || "").trim() || null;
      const res = await apiJson("/api/jobs/run-cycle", {
        method: "POST",
        body: JSON.stringify({
          version: draft.version,
          parent_version: draft.parent_version || "v1_baseline",
          mode: state.runMode,
          task_ids: state.runMode === "custom" ? Array.from(state.customTaskIds) : null,
          mine_query: mineQuery,
          concurrency: Number($("#m1ConcurrencyInput").value || 4),
        }),
      });
      toast(`🚀 已激活 ${draft.version} 并启动 Cycle #${res.job.cycle_id} 全闭环演化！`);
    } catch (err) { toast(err.message, "err"); }
  });

  // Trigger API calls
  $("#btnRunM1").addEventListener("click", async () => {
    try {
      const res = await apiJson("/api/jobs/run-agent", {
        method: "POST",
        body: JSON.stringify({
          mode: state.runMode,
          task_ids: state.runMode === "custom" ? Array.from(state.customTaskIds) : null,
          version: ($("#m1VersionInput").value || "v1_fast_demo").trim(),
          concurrency: Number($("#m1ConcurrencyInput").value || 3),
          record_cycle: $("#m1RecordCycle").checked,
        }),
      });
      toast(`已启动 M1 采集 (${res.job.total} 题)`);
    } catch (err) { toast(err.message, "err"); }
  });

  $("#btnRunM2").addEventListener("click", async () => {
    try {
      const specId = $("#m2SpecSelect").value || null;
      const query = ($("#m2QueryInput").value || "").trim() || null;
      const res = await apiJson("/api/jobs/mine", {
        method: "POST",
        body: JSON.stringify({
          spec_id: specId,
          query: specId ? null : query,
          version: state.activeVersion,
          skip_confirm: $("#m2SkipConfirm").checked,
          max_confirm: Number($("#m2MaxConfirm").value || 8),
        }),
      });
      toast(`已启动 M2 行为挖掘 (${res.job.job_id})`);
    } catch (err) { toast(err.message, "err"); }
  });

  $("#btnRunEff").addEventListener("click", async () => {
    try {
      const res = await apiJson("/api/jobs/efficiency", {
        method: "POST",
        body: JSON.stringify({
          spec_id: $("#effSpecSelect").value,
          version: state.activeVersion,
          token_budget: Number($("#effBudgetInput").value || 20000),
        }),
      });
      toast(`已启动 Figure 4a 效率对比 (${res.job.job_id})`);
    } catch (err) { toast(err.message, "err"); }
  });

  $("#btnRunM3").addEventListener("click", async () => {
    try {
      const fromReport = $("#m3ReportSelect").value || null;
      const specId = fromReport ? null : ($("#m3SpecSelect").value || null);
      const res = await apiJson("/api/jobs/build", {
        method: "POST",
        body: JSON.stringify({
          spec_id: specId,
          from_report: fromReport,
          version: state.activeVersion,
          suite_version: ($("#m3SuiteVersion").value || "v1").trim(),
          only_violated: $("#m3OnlyViolated").checked,
          skip_confirm: $("#m3SkipConfirm").checked,
        }),
      });
      toast(`已启动 M3 决策点造榜 (${res.job.job_id})`);
    } catch (err) { toast(err.message, "err"); }
  });

  $("#btnRunM4").addEventListener("click", async () => {
    try {
      const cands = ($("#m4CandidatesInput").value || "")
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean);
      const bmId = $("#m4BenchmarkSelect").value || null;
      const jLim = $("#m4JudgeLimitSelect").value ? Number($("#m4JudgeLimitSelect").value) : null;
      const res = await apiJson("/api/jobs/eval", {
        method: "POST",
        body: JSON.stringify({
          benchmark_ids: bmId ? [bmId] : null,
          candidates: cands.length ? cands : null,
          version: state.activeVersion,
          concurrency: Number($("#m4ConcurrencyInput").value || 4),
          judge_limit: jLim,
          record_cycle: $("#m4RecordCycle").checked,
        }),
      });
      toast(`已启动 M4 裁判团评测 (${res.job.job_id})`);
    } catch (err) { toast(err.message, "err"); }
  });

  // Profile load & save
  $("#profileLoadSelect").addEventListener("change", (e) => {
    loadProfileIntoWorkbench(e.target.value);
  });

  $("#btnSaveDraft").addEventListener("click", async () => {
    try {
      const res = await apiJson("/api/agents/draft", { method: "POST", body: JSON.stringify(readDraftPayload()) });
      toast(`已保存策略草案 ${res.profile.version}`);
      scheduleRefresh();
    } catch (err) { toast(err.message, "err"); }
  });

  $("#btnRunDraftCycle").addEventListener("click", async () => {
    try {
      const draft = readDraftPayload();
      await apiJson("/api/agents/draft", { method: "POST", body: JSON.stringify(draft) });
      const res = await apiJson("/api/jobs/run-agent", {
        method: "POST",
        body: JSON.stringify({
          mode: state.runMode,
          task_ids: state.runMode === "custom" ? Array.from(state.customTaskIds) : null,
          version: draft.version,
          profile_version: draft.version,
          concurrency: Number($("#m1ConcurrencyInput").value || 3),
          record_cycle: true,
          optimization_summary: draft.changelog || `Draft cycle (${draft.version})`,
        }),
      });
      toast(`已保存 ${draft.version} 并启动下一圈采集 (${res.job.total} 题)`);
    } catch (err) { toast(err.message, "err"); }
  });

  $("#btnRecordCycleNow").addEventListener("click", async () => {
    try {
      const res = await apiJson("/api/cycles/record", {
        method: "POST",
        body: JSON.stringify({
          version: state.activeVersion,
          run_mode: state.runMode,
          optimization_summary: `Snapshot (${state.activeVersion})`,
        }),
      });
      toast(`已追加 Cycle #${res.recorded.cycle_id}`);
      scheduleRefresh();
    } catch (err) { toast(err.message, "err"); }
  });

  $("#btnClearLog").addEventListener("click", () => {
    $("#eventStreamBox").innerHTML = "";
    state.eventLogCount = 0;
    $("#liveCostTicker").textContent = "实时事件：0 条";
  });

  $("#btnCloseDrawer").addEventListener("click", closeDrawer);
  $("#drawerBackdrop").addEventListener("click", closeDrawer);
  window.addEventListener("keydown", (e) => { if (e.key === "Escape") closeDrawer(); });
  window.addEventListener("resize", resizeVisibleCharts);
}

document.addEventListener("DOMContentLoaded", async () => {
  wireEvents();
  connectSSE();
  try {
    await loadOverview();
  } catch (err) {
    toast(`初始化失败: ${err.message}`, "err");
  }
});
