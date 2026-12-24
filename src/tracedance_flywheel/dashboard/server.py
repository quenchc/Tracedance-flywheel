"""FastAPI local Web Console server with SSE live stream and M1/M2/Multi-Cycle APIs."""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from tracedance_flywheel.agent.runner import SYSTEM_PROMPT_V1_BASELINE, TaskRunner
from tracedance_flywheel.agent.sandbox import load_task_specs
from tracedance_flywheel.benchmark.builder import (
    build_benchmark_from_mining_report,
    build_benchmark_from_spec_or_query,
)
from tracedance_flywheel.catalog.specs import load_spec_by_id
from tracedance_flywheel.config import AppConfig, load_config
from tracedance_flywheel.dashboard.data_loader import (
    build_cycle_snapshot_from_artifacts,
    compute_flywheel_stages,
    ensure_initial_cycle,
    get_benchmark_detail,
    get_benchmark_instance_detail,
    get_eval_case_detail,
    get_eval_run_detail,
    get_export_detail,
    get_gate_detail,
    get_trace_detail,
    list_trace_versions,
    load_benchmark_artifacts,
    load_eval_artifacts,
    load_flywheel_artifacts,
    load_mining_artifacts,
    summarize_trace_corpus,
)
from tracedance_flywheel.dashboard.presets import (
    ensure_baseline_profile,
    get_presets,
    list_agent_profiles,
    load_agent_profile,
    resolve_task_specs,
    save_agent_profile,
)
from tracedance_flywheel.dashboard.telemetry import CycleStore, FlywheelEventBus
from tracedance_flywheel.evaluation.report import (
    list_eval_runs,
    load_eval_run,
    run_full_m4_evaluation,
)
from tracedance_flywheel.evaluation.runner import (
    default_comparison_candidates,
    resolve_candidate_spec,
)
from tracedance_flywheel.flywheel.data_exporter import export_training_datasets
from tracedance_flywheel.flywheel.improver import generate_improvement_proposal
from tracedance_flywheel.flywheel.orchestrator import run_flywheel_cycle
from tracedance_flywheel.flywheel.regression import run_regression_gate
from tracedance_flywheel.llm_client import DeepSeekClient
from tracedance_flywheel.mining.efficiency import run_efficiency_comparison
from tracedance_flywheel.mining.pipeline import run_mining_pipeline, save_mining_report
from tracedance_flywheel.schema import (
    AgentProfile,
    MiningReport,
    RunMode,
    SessionTrace,
    SynthesisIterationRecord,
    TokenUsage,
    utc_now_iso,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"


class RunAgentJobRequest(BaseModel):
    mode: RunMode = "fast_demo"
    task_ids: Optional[list[str]] = None
    version: str = "v1_demo"
    profile_version: Optional[str] = None
    role: str = "source_agent"
    concurrency: int = Field(default=3, ge=1, le=8)
    record_cycle: bool = True
    optimization_summary: str = ""


class MineJobRequest(BaseModel):
    query: Optional[str] = None
    spec_id: Optional[str] = None
    version: str = "v1_baseline"
    skip_confirm: bool = False
    force_synthesize: bool = False
    max_rounds: int = Field(default=5, ge=1, le=8)
    max_confirm: Optional[int] = Field(default=12, ge=1, le=100)


class EfficiencyJobRequest(BaseModel):
    spec_id: str
    version: str = "v1_baseline"
    token_budget: int = Field(default=20000, ge=2000, le=200000)


class BuildBenchmarkJobRequest(BaseModel):
    spec_id: Optional[str] = None
    from_report: Optional[str] = None
    version: str = "v1_baseline"
    suite_version: str = "v1"
    benchmark_id: Optional[str] = None
    skip_confirm: bool = False
    only_violated: bool = False
    allow_harness_forced: bool = False
    max_per_session: Optional[int] = Field(default=None, ge=1, le=20)
    max_confirm: Optional[int] = Field(default=16, ge=1, le=100)


class EvalJobRequest(BaseModel):
    benchmark_ids: Optional[list[str]] = None
    candidates: Optional[list[str]] = None
    run_id: Optional[str] = None
    version: str = "v1_baseline"
    baseline_candidate: Optional[str] = None
    pass_threshold: float = Field(default=4.0, ge=1.0, le=5.0)
    concurrency: int = Field(default=4, ge=1, le=8)
    max_instances_per_benchmark: Optional[int] = Field(default=None, ge=1, le=200)
    judge_limit: Optional[int] = Field(default=None, ge=1, le=5)
    record_cycle: bool = True


class RecordCycleRequest(BaseModel):
    version: str = "v1_baseline"
    run_mode: RunMode = "fast_demo"
    optimization_summary: str = ""
    cycle_id: Optional[int] = None


class SaveAgentDraftRequest(BaseModel):
    version: str
    parent_version: Optional[str] = "v1_baseline"
    role_name: str = "source_agent"
    model: str = "deepseek-chat"
    temperature: Optional[float] = 0.7
    system_prompt: str = SYSTEM_PROMPT_V1_BASELINE
    guardrail_patches: list[str] = Field(default_factory=list)
    tool_guidance_patches: list[str] = Field(default_factory=list)
    changelog: str = ""
    status: str = "draft"


class ImproveJobRequest(BaseModel):
    eval_run_id: Optional[str] = None
    baseline_version: str = "v1_baseline"
    proposed_version: Optional[str] = None
    baseline_candidate_id: Optional[str] = None
    target_spec_ids: Optional[list[str]] = None
    max_targets: int = Field(default=3, ge=1, le=7)
    model_override: Optional[str] = None
    temperature_override: Optional[float] = None
    also_export: bool = True


class ExportTrainingRequest(BaseModel):
    eval_run_ids: Optional[list[str]] = None
    export_id: Optional[str] = None
    min_chosen_score: float = Field(default=4.0, ge=1.0, le=5.0)
    max_rejected_score: float = Field(default=2.5, ge=0.0, le=4.0)
    min_score_gap: float = Field(default=1.5, ge=0.5, le=5.0)
    include_source_rejected: bool = True


class GateJobRequest(BaseModel):
    baseline: str = "profile:v1_baseline"
    candidate: str = "profile:v2"
    from_eval_run_id: Optional[str] = None
    target_spec_ids: Optional[list[str]] = None
    fixed_benchmark_ids: Optional[list[str]] = None
    dynamic_benchmark_ids: Optional[list[str]] = None
    concurrency: int = Field(default=4, ge=1, le=8)
    judge_limit: Optional[int] = Field(default=None, ge=1, le=5)
    max_instances_per_benchmark: Optional[int] = Field(default=None, ge=1, le=200)
    export_training: bool = True
    record_cycle: bool = True
    run_mode: RunMode = "full"


class RunCycleJobRequest(BaseModel):
    version: str
    parent_version: str = "v1_baseline"
    mode: RunMode = "fast_demo"
    task_ids: Optional[list[str]] = None
    mine_query: Optional[str] = None
    mine_spec_id: Optional[str] = None
    target_spec_ids: Optional[list[str]] = None
    concurrency: int = Field(default=4, ge=1, le=8)
    judge_limit: Optional[int] = Field(default=None, ge=1, le=5)
    max_instances_per_benchmark: Optional[int] = Field(default=None, ge=1, le=200)
    skip_m1: bool = False
    skip_m2_m3: bool = False
    auto_draft_next: bool = False


class DashboardState:
    """Shared server runtime holding config, telemetry bus, cycle ledger, and jobs."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.event_bus = FlywheelEventBus(
            events_path=config.events_jsonl_path,
            cycles_path=config.cycles_jsonl_path,
        )
        self.cycle_store = CycleStore(config.cycles_jsonl_path)
        self.jobs: dict[str, dict[str, Any]] = {}
        self.active_stages: set[str] = set()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._watcher_task: Optional[asyncio.Task[Any]] = None

        ensure_baseline_profile(config.agents_dir)
        ensure_initial_cycle(config, self.cycle_store)

    def spawn_task(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", text.strip().lower()).strip("_")
    return (slug[:36] or "run")


def create_app(config: Optional[AppConfig] = None) -> FastAPI:
    """Create the configured FastAPI application for the TraceDance Web Console."""
    cfg = config or load_config()
    state = DashboardState(cfg)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        state._watcher_task = asyncio.create_task(
            state.event_bus.watch_external_updates(poll_interval=0.5)
        )
        try:
            yield
        finally:
            if state._watcher_task is not None:
                state._watcher_task.cancel()
                try:
                    await state._watcher_task
                except asyncio.CancelledError:
                    pass
            for t in list(state._tasks):
                t.cancel()

    app = FastAPI(
        title="TraceWheel · TraceDance Agent Data Flywheel Console",
        version="0.2.5",
        lifespan=lifespan,
    )
    app.state.dashboard = state

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        index_html = STATIC_DIR / "index.html"
        if not index_html.is_file():
            raise HTTPException(status_code=404, detail="Dashboard UI assets not found")
        return FileResponse(index_html)

    @app.get("/api/overview")
    async def api_overview(version: Optional[str] = None) -> dict[str, Any]:
        versions = list_trace_versions(cfg.traces_dir)
        active_version = version or (
            "v1_baseline" if "v1_baseline" in versions else (versions[0] if versions else "v1_baseline")
        )
        all_tasks = load_task_specs(cfg.tasks_dir)
        presets = [p.model_dump() for p in get_presets(all_tasks)]
        cycles = [c.model_dump() for c in state.cycle_store.list_cycles()]
        trace_summary = summarize_trace_corpus(cfg, version=active_version)
        mining = load_mining_artifacts(cfg)
        benchmarks = load_benchmark_artifacts(cfg)
        evals = load_eval_artifacts(cfg)
        flywheel = load_flywheel_artifacts(cfg)
        stages = compute_flywheel_stages(
            cfg,
            active_stages=state.active_stages,
            version=active_version,
        )
        profiles = [p.model_dump() for p in list_agent_profiles(cfg.agents_dir)]
        recent_events = [e.model_dump() for e in state.event_bus.read_recent(limit=80)]

        return {
            "active_version": active_version,
            "versions": versions,
            "stages": stages,
            "active_stages": sorted(state.active_stages),
            "cycles": cycles,
            "presets": presets,
            "tasks": [
                {
                    "task_id": t.task_id,
                    "title": t.title,
                    "category": t.category,
                    "target_behaviors": t.target_behaviors,
                    "max_turns": t.max_turns,
                }
                for t in all_tasks
            ],
            "traces": trace_summary,
            "mining": mining,
            "benchmarks": benchmarks,
            "evals": evals,
            "flywheel": flywheel,
            "profiles": profiles,
            "recent_events": recent_events,
            "jobs": list(state.jobs.values())[-20:],
        }

    @app.get("/api/presets")
    async def api_presets() -> dict[str, Any]:
        all_tasks = load_task_specs(cfg.tasks_dir)
        return {
            "presets": [p.model_dump() for p in get_presets(all_tasks)],
            "tasks": [
                {
                    "task_id": t.task_id,
                    "title": t.title,
                    "category": t.category,
                    "target_behaviors": t.target_behaviors,
                    "max_turns": t.max_turns,
                }
                for t in all_tasks
            ],
        }

    @app.get("/api/cycles")
    async def api_cycles() -> dict[str, Any]:
        return {
            "cycles": [c.model_dump() for c in state.cycle_store.list_cycles()],
            "next_cycle_id": state.cycle_store.next_cycle_id(),
        }

    @app.post("/api/cycles/record")
    async def api_record_cycle(req: RecordCycleRequest) -> dict[str, Any]:
        cid = req.cycle_id or state.cycle_store.next_cycle_id()
        snap = build_cycle_snapshot_from_artifacts(
            cfg,
            cycle_id=cid,
            version=req.version,
            run_mode=req.run_mode,
            optimization_summary=req.optimization_summary,
        )
        state.cycle_store.append_cycle(snap, event_bus=state.event_bus)
        return {
            "recorded": snap.model_dump(),
            "cycles": [c.model_dump() for c in state.cycle_store.list_cycles()],
        }

    @app.get("/api/traces")
    async def api_traces(version: str = Query(default="v1_baseline")) -> dict[str, Any]:
        return summarize_trace_corpus(cfg, version=version)

    @app.get("/api/traces/{session_id}")
    async def api_trace_detail(
        session_id: str,
        version: Optional[str] = Query(default=None),
    ) -> dict[str, Any]:
        detail = get_trace_detail(cfg, session_id=session_id, version=version)
        if detail is None:
            raise HTTPException(status_code=404, detail=f"Trace not found: {session_id}")
        return detail

    @app.get("/api/mining/catalog")
    async def api_mining_catalog() -> dict[str, Any]:
        mining = load_mining_artifacts(cfg)
        return {
            "catalog_specs": mining["catalog_specs"],
            "synthesized_specs": mining["synthesized_specs"],
        }

    @app.get("/api/mining/reports")
    async def api_mining_reports() -> dict[str, Any]:
        return load_mining_artifacts(cfg)

    @app.get("/api/benchmarks")
    async def api_benchmarks() -> dict[str, Any]:
        return load_benchmark_artifacts(cfg)

    @app.get("/api/benchmarks/{benchmark_id}")
    async def api_benchmark_detail(benchmark_id: str) -> dict[str, Any]:
        detail = get_benchmark_detail(cfg, benchmark_id)
        if detail is None:
            raise HTTPException(status_code=404, detail=f"Benchmark not found: {benchmark_id}")
        return detail

    @app.get("/api/benchmarks/{benchmark_id}/instances/{instance_id}")
    async def api_benchmark_instance_detail(
        benchmark_id: str,
        instance_id: str,
    ) -> dict[str, Any]:
        detail = get_benchmark_instance_detail(cfg, benchmark_id, instance_id)
        if detail is None:
            raise HTTPException(
                status_code=404,
                detail=f"Instance {instance_id!r} not found in benchmark {benchmark_id!r}",
            )
        return detail

    @app.get("/api/benchmarks/{benchmark_id}/report", include_in_schema=False)
    async def api_benchmark_html_report(benchmark_id: str) -> HTMLResponse:
        bm_dir = cfg.benchmarks_dir / benchmark_id
        html_path = bm_dir / "review.html"
        if not html_path.is_file():
            raise HTTPException(status_code=404, detail=f"Review HTML report not found for {benchmark_id}")
        return HTMLResponse(html_path.read_text(encoding="utf-8"))

    @app.get("/api/evals")
    async def api_evals() -> dict[str, Any]:
        return load_eval_artifacts(cfg)

    @app.get("/api/evals/{run_id}")
    async def api_eval_detail(run_id: str) -> dict[str, Any]:
        detail = get_eval_run_detail(cfg, run_id)
        if detail is None:
            raise HTTPException(status_code=404, detail=f"Evaluation run not found: {run_id}")
        return detail

    @app.get("/api/evals/{run_id}/cases/{instance_id}")
    async def api_eval_case_detail(run_id: str, instance_id: str) -> dict[str, Any]:
        detail = get_eval_case_detail(cfg, run_id, instance_id)
        if detail is None:
            raise HTTPException(
                status_code=404,
                detail=f"Case {instance_id!r} not found in evaluation run {run_id!r}",
            )
        return detail

    @app.get("/api/evals/{run_id}/report", include_in_schema=False)
    async def api_eval_md_report(run_id: str) -> FileResponse:
        md_path = cfg.eval_runs_dir / run_id / "report.md"
        if not md_path.is_file():
            raise HTTPException(status_code=404, detail=f"Markdown report not found for {run_id}")
        return FileResponse(md_path, media_type="text/markdown; charset=utf-8")

    @app.get("/api/flywheel")
    async def api_flywheel() -> dict[str, Any]:
        return load_flywheel_artifacts(cfg)

    @app.get("/api/flywheel/gates/{gate_id}")
    async def api_gate_detail(gate_id: str) -> dict[str, Any]:
        detail = get_gate_detail(cfg, gate_id)
        if detail is None:
            raise HTTPException(status_code=404, detail=f"Regression gate not found: {gate_id}")
        return detail

    @app.get("/api/flywheel/gates/{gate_id}/report", include_in_schema=False)
    async def api_gate_md_report(gate_id: str) -> FileResponse:
        md_path = cfg.gates_dir / gate_id / "gate_report.md"
        if not md_path.is_file():
            raise HTTPException(status_code=404, detail=f"Gate markdown report not found for {gate_id}")
        return FileResponse(md_path, media_type="text/markdown; charset=utf-8")

    @app.get("/api/flywheel/exports/{export_id}")
    async def api_export_detail(
        export_id: str,
        limit: int = Query(default=12, ge=1, le=50),
    ) -> dict[str, Any]:
        detail = get_export_detail(cfg, export_id, sft_limit=limit, dpo_limit=limit)
        if detail is None:
            raise HTTPException(status_code=404, detail=f"Training export not found: {export_id}")
        return detail

    @app.get("/api/flywheel/exports/{export_id}/preview", include_in_schema=False)
    async def api_export_preview_md(export_id: str) -> FileResponse:
        md_path = cfg.training_exports_dir / export_id / "preview.md"
        if not md_path.is_file():
            raise HTTPException(status_code=404, detail=f"Export preview not found for {export_id}")
        return FileResponse(md_path, media_type="text/markdown; charset=utf-8")

    @app.get("/api/agents")
    async def api_agents() -> dict[str, Any]:
        return {
            "profiles": [p.model_dump() for p in list_agent_profiles(cfg.agents_dir)]
        }

    @app.post("/api/agents/draft")
    async def api_save_agent_draft(req: SaveAgentDraftRequest) -> dict[str, Any]:
        status_val = req.status if req.status in ("active", "draft", "archived") else "draft"
        profile = AgentProfile(
            version=req.version.strip(),
            parent_version=req.parent_version,
            role_name=req.role_name,
            model=req.model,
            temperature=req.temperature,
            system_prompt=req.system_prompt,
            guardrail_patches=[p.strip() for p in req.guardrail_patches if p.strip()],
            tool_guidance_patches=[p.strip() for p in req.tool_guidance_patches if p.strip()],
            changelog=req.changelog.strip(),
            status=status_val,  # type: ignore[arg-type]
        )
        try:
            saved_path = save_agent_profile(cfg.agents_dir, profile)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        state.event_bus.emit(
            stage="m5_improve",
            event_type="log",
            cycle_id=state.cycle_store.next_cycle_id(),
            version=profile.version,
            message=f"Saved AgentProfile draft `{profile.version}` ({len(profile.guardrail_patches)} guardrails, {len(profile.tool_guidance_patches)} tool patches)",
            payload={"path": str(saved_path), "version": profile.version},
        )
        return {
            "saved_path": str(saved_path),
            "profile": profile.model_dump(),
            "profiles": [p.model_dump() for p in list_agent_profiles(cfg.agents_dir)],
        }

    @app.get("/api/events")
    async def api_events(limit: int = Query(default=120, ge=1, le=500)) -> dict[str, Any]:
        return {
            "events": [e.model_dump() for e in state.event_bus.read_recent(limit=limit)]
        }

    @app.get("/api/events/stream")
    async def api_events_stream(request: Request) -> StreamingResponse:
        queue = state.event_bus.subscribe()

        async def _generator():
            try:
                hello = {"status": "connected", "timestamp": utc_now_iso()}
                yield f"event: connected\ndata: {json.dumps(hello, ensure_ascii=False)}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        ev_name, payload = await asyncio.wait_for(queue.get(), timeout=15.0)
                        yield f"event: {ev_name}\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"
            finally:
                state.event_bus.unsubscribe(queue)

        return StreamingResponse(
            _generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/api/jobs")
    async def api_jobs() -> dict[str, Any]:
        return {"jobs": list(state.jobs.values())[-30:]}

    @app.post("/api/jobs/run-agent")
    async def api_job_run_agent(req: RunAgentJobRequest) -> dict[str, Any]:
        all_tasks = load_task_specs(cfg.tasks_dir)
        try:
            selected_specs = resolve_task_specs(
                all_tasks,
                mode=req.mode,
                custom_task_ids=req.task_ids,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        # Resolve optional AgentProfile for system_prompt/model/temperature
        profile = load_agent_profile(cfg.agents_dir, req.profile_version or req.version)
        role_cfg = cfg.get_role(profile.role_name if profile else req.role).model_copy()
        if profile is not None:
            role_cfg.model = profile.model
            if profile.temperature is not None:
                role_cfg.temperature = profile.temperature
        system_prompt = (
            profile.render_system_prompt() if profile is not None else SYSTEM_PROMPT_V1_BASELINE
        )

        try:
            cfg.resolve_api_key(role_cfg, required=True)
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        job_id = f"m1_{uuid.uuid4().hex[:8]}"
        cycle_id = state.cycle_store.next_cycle_id() if req.record_cycle else max(1, len(state.cycle_store.list_cycles()))
        job_rec: dict[str, Any] = {
            "job_id": job_id,
            "stage": "m1_collect",
            "status": "running",
            "version": req.version,
            "mode": req.mode,
            "total": len(selected_specs),
            "completed": 0,
            "started_at": utc_now_iso(),
            "finished_at": None,
            "error": None,
        }
        state.jobs[job_id] = job_rec

        async def _run() -> None:
            state.active_stages.add("m1_collect")
            state.event_bus.emit(
                stage="m1_collect",
                event_type="stage_start",
                cycle_id=cycle_id,
                version=req.version,
                current=0,
                total=len(selected_specs),
                message=f"Starting M1 collection ({req.mode}, {len(selected_specs)} tasks, model={role_cfg.model})",
                payload={"job_id": job_id, "task_ids": [s.task_id for s in selected_specs]},
            )
            completed_count = 0
            agg_usage = TokenUsage()
            try:
                runner = TaskRunner(
                    config=cfg,
                    role_cfg=role_cfg,
                    agent_version=req.version,
                    system_prompt=system_prompt,
                    concurrency=req.concurrency,
                )

                def _on_complete(_idx: int, total: int, spec: Any, trace: SessionTrace) -> None:
                    nonlocal completed_count, agg_usage
                    completed_count += 1
                    agg_usage = agg_usage.add(trace.total_usage)
                    job_rec["completed"] = completed_count
                    redactions = sum(len(ev.redactions) for ev in trace.events)
                    tool_errs = sum(
                        1 for ev in trace.events if ev.tool_result is not None and not ev.tool_result.ok
                    )
                    state.event_bus.emit(
                        stage="m1_collect",
                        event_type="progress",
                        cycle_id=cycle_id,
                        version=req.version,
                        current=completed_count,
                        total=total,
                        usage=trace.total_usage,
                        message=(
                            f"[{completed_count}/{total}] {spec.task_id} -> {trace.status} "
                            f"(events={len(trace.events)}, errs={tool_errs}, redactions={redactions})"
                        ),
                        payload={
                            "job_id": job_id,
                            "task_id": spec.task_id,
                            "session_id": trace.session_id,
                            "status": trace.status,
                        },
                    )

                await runner.run_batch(selected_specs, on_task_complete=_on_complete)

                job_rec["status"] = "completed"
                job_rec["finished_at"] = utc_now_iso()
                state.event_bus.emit(
                    stage="m1_collect",
                    event_type="stage_complete",
                    cycle_id=cycle_id,
                    version=req.version,
                    current=len(selected_specs),
                    total=len(selected_specs),
                    usage=agg_usage,
                    message=(
                        f"M1 collection complete for `{req.version}`: {completed_count} sessions, "
                        f"{agg_usage.total_tokens:,} tokens (${agg_usage.estimated_cost_usd:.4f})"
                    ),
                    payload={"job_id": job_id, "version": req.version},
                )

                if req.record_cycle:
                    snap = build_cycle_snapshot_from_artifacts(
                        cfg,
                        cycle_id=state.cycle_store.next_cycle_id(),
                        version=req.version,
                        run_mode=req.mode,
                        optimization_summary=req.optimization_summary
                        or (profile.changelog if profile else f"UI {req.mode} run for {req.version}"),
                    )
                    state.cycle_store.append_cycle(snap, event_bus=state.event_bus)
            except Exception as exc:
                job_rec["status"] = "failed"
                job_rec["error"] = f"{type(exc).__name__}: {exc}"
                job_rec["finished_at"] = utc_now_iso()
                state.event_bus.emit(
                    stage="m1_collect",
                    event_type="stage_error",
                    cycle_id=cycle_id,
                    version=req.version,
                    message=f"M1 collection failed: {exc}",
                    payload={"job_id": job_id, "error": str(exc)},
                )
            finally:
                state.active_stages.discard("m1_collect")

        state.spawn_task(_run())
        return {"job": job_rec}

    @app.post("/api/jobs/mine")
    async def api_job_mine(req: MineJobRequest) -> dict[str, Any]:
        if not req.query and not req.spec_id:
            raise HTTPException(status_code=400, detail="Provide either `query` or `spec_id`.")

        trace_dir = cfg.traces_dir / req.version
        from tracedance_flywheel.agent.recorder import load_traces_dir

        traces = load_traces_dir(trace_dir)
        if not traces:
            raise HTTPException(status_code=404, detail=f"No traces found for version `{req.version}`")

        if not req.skip_confirm or req.query:
            try:
                cfg.resolve_api_key(required=True)
            except RuntimeError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        job_id = f"m2_{uuid.uuid4().hex[:8]}"
        current_cycle = max(1, len(state.cycle_store.list_cycles()))
        job_rec: dict[str, Any] = {
            "job_id": job_id,
            "stage": "m2_mine",
            "status": "running",
            "version": req.version,
            "query": req.query,
            "spec_id": req.spec_id,
            "started_at": utc_now_iso(),
            "finished_at": None,
            "error": None,
        }
        state.jobs[job_id] = job_rec

        async def _run() -> None:
            state.active_stages.add("m2_mine")
            label = req.query or f"spec:{req.spec_id}"
            state.event_bus.emit(
                stage="m2_mine",
                event_type="stage_start",
                cycle_id=current_cycle,
                version=req.version,
                message=f"Starting M2 mining on `{req.version}` ({len(traces)} sessions): {label}",
                payload={"job_id": job_id, "query": req.query, "spec_id": req.spec_id},
            )

            def _on_round(rec: SynthesisIterationRecord) -> None:
                state.event_bus.emit(
                    stage="m2_mine",
                    event_type="progress",
                    cycle_id=current_cycle,
                    version=req.version,
                    current=rec.round_index,
                    total=req.max_rounds,
                    message=(
                        f"Synthesis Round {rec.round_index}: spec={rec.spec_id or '-'} "
                        f"hits={rec.total_candidate_hits} confirmed={rec.confirmed_hits}/{rec.sampled_hits} "
                        f"({rec.confirmation_rate:.1%}) accepted={rec.accepted}"
                    ),
                    payload={"job_id": job_id, "round": rec.model_dump()},
                )

            try:
                async with DeepSeekClient(cfg) as client:
                    report = await run_mining_pipeline(
                        client,
                        traces=traces,
                        query=req.query,
                        spec_id=req.spec_id,
                        specs_dir=cfg.specs_dir,
                        force_synthesize=req.force_synthesize,
                        max_rounds=req.max_rounds,
                        max_confirm=req.max_confirm,
                        skip_confirm=req.skip_confirm,
                        on_synthesis_round=_on_round,
                    )

                ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
                slug = _slugify(req.spec_id or (report.spec_ids[0] if report.spec_ids else (req.query or "query")))
                out_path = cfg.mining_runs_dir / f"ui_mine_{ts}_{slug}.json"
                save_mining_report(report, out_path)

                positives = sum(1 for c in report.confirmed_events if c.confirmed)
                job_rec["status"] = "completed"
                job_rec["finished_at"] = utc_now_iso()
                job_rec["report_file"] = out_path.name
                state.event_bus.emit(
                    stage="m2_mine",
                    event_type="stage_complete",
                    cycle_id=current_cycle,
                    version=req.version,
                    usage=report.total_usage,
                    message=(
                        f"M2 mining complete ({report.mode}): hits={len(report.candidate_hits)}, "
                        f"confirmed={positives}/{len(report.confirmed_events)}, "
                        f"anchor={report.anchor_elapsed_ms}ms, tokens={report.total_usage.total_tokens:,}"
                    ),
                    payload={"job_id": job_id, "report_file": out_path.name, "mode": report.mode},
                )
            except Exception as exc:
                job_rec["status"] = "failed"
                job_rec["error"] = f"{type(exc).__name__}: {exc}"
                job_rec["finished_at"] = utc_now_iso()
                state.event_bus.emit(
                    stage="m2_mine",
                    event_type="stage_error",
                    cycle_id=current_cycle,
                    version=req.version,
                    message=f"M2 mining failed: {exc}",
                    payload={"job_id": job_id, "error": str(exc)},
                )
            finally:
                state.active_stages.discard("m2_mine")

        state.spawn_task(_run())
        return {"job": job_rec}

    @app.post("/api/jobs/efficiency")
    async def api_job_efficiency(req: EfficiencyJobRequest) -> dict[str, Any]:
        from tracedance_flywheel.agent.recorder import load_traces_dir

        traces = load_traces_dir(cfg.traces_dir / req.version)
        if not traces:
            raise HTTPException(status_code=404, detail=f"No traces found for version `{req.version}`")
        try:
            spec = load_spec_by_id(req.spec_id, specs_dir=cfg.specs_dir)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        try:
            cfg.resolve_api_key(required=True)
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        job_id = f"m2eff_{uuid.uuid4().hex[:8]}"
        current_cycle = max(1, len(state.cycle_store.list_cycles()))
        job_rec: dict[str, Any] = {
            "job_id": job_id,
            "stage": "m2_efficiency",
            "status": "running",
            "version": req.version,
            "spec_id": req.spec_id,
            "token_budget": req.token_budget,
            "started_at": utc_now_iso(),
            "finished_at": None,
            "error": None,
        }
        state.jobs[job_id] = job_rec

        async def _run() -> None:
            state.active_stages.add("m2_efficiency")
            state.event_bus.emit(
                stage="m2_efficiency",
                event_type="stage_start",
                cycle_id=current_cycle,
                version=req.version,
                message=(
                    f"Starting Figure 4a efficiency benchmark for `{spec.spec_id}` "
                    f"(budget={req.token_budget:,} tokens, {len(traces)} sessions)"
                ),
                payload={"job_id": job_id, "spec_id": spec.spec_id},
            )
            try:
                async with DeepSeekClient(cfg) as client:
                    comp = await run_efficiency_comparison(
                        client,
                        spec=spec,
                        traces=traces,
                        token_budget=req.token_budget,
                    )
                ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
                out_path = cfg.mining_runs_dir / f"ui_efficiency_{ts}_{_slugify(spec.spec_id)}.json"
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(
                    json.dumps(comp.model_dump(), indent=2, ensure_ascii=False),
                    encoding="utf-8",
                )
                job_rec["status"] = "completed"
                job_rec["finished_at"] = utc_now_iso()
                job_rec["report_file"] = out_path.name
                state.event_bus.emit(
                    stage="m2_efficiency",
                    event_type="stage_complete",
                    cycle_id=current_cycle,
                    version=req.version,
                    message=f"Figure 4a efficiency experiment saved to {out_path.name}",
                    payload={"job_id": job_id, "report_file": out_path.name},
                )
            except Exception as exc:
                job_rec["status"] = "failed"
                job_rec["error"] = f"{type(exc).__name__}: {exc}"
                job_rec["finished_at"] = utc_now_iso()
                state.event_bus.emit(
                    stage="m2_efficiency",
                    event_type="stage_error",
                    cycle_id=current_cycle,
                    version=req.version,
                    message=f"Efficiency benchmark failed: {exc}",
                    payload={"job_id": job_id, "error": str(exc)},
                )
            finally:
                state.active_stages.discard("m2_efficiency")

        state.spawn_task(_run())
        return {"job": job_rec}

    @app.post("/api/jobs/build")
    async def api_job_build(req: BuildBenchmarkJobRequest) -> dict[str, Any]:
        from tracedance_flywheel.agent.recorder import load_traces_dir

        if not req.spec_id and not req.from_report:
            raise HTTPException(
                status_code=400,
                detail="Provide either `spec_id` or `from_report` (mining report filename).",
            )

        traces = load_traces_dir(cfg.traces_dir / req.version)
        if not traces:
            raise HTTPException(status_code=404, detail=f"No traces found for version `{req.version}`")

        report_path: Optional[Path] = None
        if req.from_report:
            candidate = cfg.mining_runs_dir / Path(req.from_report).name
            if not candidate.is_file():
                raise HTTPException(status_code=404, detail=f"Mining report not found: {req.from_report}")
            report_path = candidate
        else:
            assert req.spec_id is not None
            try:
                load_spec_by_id(req.spec_id, specs_dir=cfg.specs_dir)
            except KeyError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            if not req.skip_confirm:
                try:
                    cfg.resolve_api_key(required=True)
                except RuntimeError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc

        job_id = f"m3_{uuid.uuid4().hex[:8]}"
        current_cycle = max(1, len(state.cycle_store.list_cycles()))
        job_rec: dict[str, Any] = {
            "job_id": job_id,
            "stage": "m3_build",
            "status": "running",
            "version": req.version,
            "spec_id": req.spec_id,
            "from_report": req.from_report,
            "started_at": utc_now_iso(),
            "finished_at": None,
            "error": None,
        }
        state.jobs[job_id] = job_rec

        async def _run() -> None:
            state.active_stages.add("m3_build")
            label = req.from_report or req.spec_id or "benchmark"
            state.event_bus.emit(
                stage="m3_build",
                event_type="stage_start",
                cycle_id=current_cycle,
                version=req.version,
                message=f"Starting M3 decision-point benchmark build ({label}) on `{req.version}`",
                payload={"job_id": job_id, "spec_id": req.spec_id, "from_report": req.from_report},
            )

            def _on_prog(cur: int, tot: int, msg: str) -> None:
                state.event_bus.emit(
                    stage="m3_build",
                    event_type="progress",
                    cycle_id=current_cycle,
                    version=req.version,
                    current=cur,
                    total=tot,
                    message=msg,
                    payload={"job_id": job_id},
                )

            try:
                if report_path is not None:
                    report = MiningReport.model_validate(
                        json.loads(report_path.read_text(encoding="utf-8"))
                    )
                    manifest, _spec, _instances, _out_dir = build_benchmark_from_mining_report(
                        report=report,
                        traces=traces,
                        benchmarks_dir=cfg.benchmarks_dir,
                        source_trace_version=req.version,
                        suite_version=req.suite_version,
                        benchmark_id=req.benchmark_id,
                        spec_id_filter=req.spec_id,
                        only_confirmed=not req.skip_confirm,
                        only_violated=req.only_violated,
                        allow_harness_forced=req.allow_harness_forced,
                        max_per_session=req.max_per_session,
                        mining_report_source=report_path.name,
                        on_instance_progress=_on_prog,
                    )
                else:
                    async with DeepSeekClient(cfg) as client:
                        manifest, _spec, _instances, _out_dir = await build_benchmark_from_spec_or_query(
                            client,
                            traces=traces,
                            benchmarks_dir=cfg.benchmarks_dir,
                            specs_dir=cfg.specs_dir,
                            spec_id=req.spec_id,
                            source_trace_version=req.version,
                            suite_version=req.suite_version,
                            benchmark_id=req.benchmark_id,
                            skip_confirm=req.skip_confirm,
                            only_violated=req.only_violated,
                            allow_harness_forced=req.allow_harness_forced,
                            max_per_session=req.max_per_session,
                            max_confirm=req.max_confirm,
                            on_instance_progress=_on_prog,
                        )

                job_rec["status"] = "completed"
                job_rec["finished_at"] = utc_now_iso()
                job_rec["benchmark_id"] = manifest.benchmark_id
                job_rec["instance_count"] = manifest.instance_count
                state.event_bus.emit(
                    stage="m3_build",
                    event_type="stage_complete",
                    cycle_id=current_cycle,
                    version=req.version,
                    usage=manifest.build_usage,
                    message=(
                        f"M3 benchmark `{manifest.benchmark_id}` built: {manifest.instance_count} instances "
                        f"(violated={manifest.source_violated_count}, filtered={manifest.rejected_count})"
                    ),
                    payload={
                        "job_id": job_id,
                        "benchmark_id": manifest.benchmark_id,
                        "instance_count": manifest.instance_count,
                    },
                )
            except Exception as exc:
                job_rec["status"] = "failed"
                job_rec["error"] = f"{type(exc).__name__}: {exc}"
                job_rec["finished_at"] = utc_now_iso()
                state.event_bus.emit(
                    stage="m3_build",
                    event_type="stage_error",
                    cycle_id=current_cycle,
                    version=req.version,
                    message=f"M3 benchmark build failed: {exc}",
                    payload={"job_id": job_id, "error": str(exc)},
                )
            finally:
                state.active_stages.discard("m3_build")

        state.spawn_task(_run())
        return {"job": job_rec}

    @app.post("/api/jobs/eval")
    async def api_job_eval(req: EvalJobRequest) -> dict[str, Any]:
        try:
            cfg.resolve_api_key(required=True)
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        benchmarks = load_benchmark_artifacts(cfg)
        if benchmarks["benchmarks_count"] == 0:
            raise HTTPException(status_code=404, detail="No built M3 benchmarks found. Build benchmarks first.")

        try:
            candidates = (
                [resolve_candidate_spec(tok, cfg) for tok in req.candidates]
                if req.candidates
                else default_comparison_candidates(cfg)
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        judges = list(cfg.roles.judge_panel)
        if req.judge_limit is not None:
            judges = judges[: max(1, req.judge_limit)]

        job_id = f"m4_{uuid.uuid4().hex[:8]}"
        current_cycle = max(1, len(state.cycle_store.list_cycles()))
        job_rec: dict[str, Any] = {
            "job_id": job_id,
            "stage": "m4_eval",
            "status": "running",
            "version": req.version,
            "candidates": [c.candidate_id for c in candidates],
            "benchmark_ids": req.benchmark_ids,
            "started_at": utc_now_iso(),
            "finished_at": None,
            "error": None,
        }
        state.jobs[job_id] = job_rec

        async def _run() -> None:
            state.active_stages.add("m4_eval")
            state.event_bus.emit(
                stage="m4_eval",
                event_type="stage_start",
                cycle_id=current_cycle,
                version=req.version,
                message=(
                    f"Starting M4 continuation & Judge Panel evaluation: "
                    f"{' vs '.join(c.label for c in candidates)} ({len(judges)} judges)"
                ),
                payload={"job_id": job_id, "candidates": [c.candidate_id for c in candidates]},
            )

            def _on_phase(phase: str, msg: str) -> None:
                state.event_bus.emit(
                    stage="m4_eval",
                    event_type="log",
                    cycle_id=current_cycle,
                    version=req.version,
                    message=msg,
                    payload={"job_id": job_id, "phase": phase},
                )

            def _on_prog(
                phase: str,
                cur: int,
                tot: int,
                msg: str,
                usage: Optional[TokenUsage],
            ) -> None:
                state.event_bus.emit(
                    stage="m4_eval",
                    event_type="progress",
                    cycle_id=current_cycle,
                    version=req.version,
                    current=cur,
                    total=tot,
                    usage=usage,
                    message=f"[{phase}] {msg}",
                    payload={"job_id": job_id, "phase": phase},
                )

            try:
                report, _run_dir = await run_full_m4_evaluation(
                    cfg,
                    benchmark_ids=req.benchmark_ids,
                    candidates=candidates,
                    judges=judges,
                    run_id=req.run_id,
                    pass_threshold=req.pass_threshold,
                    concurrency=req.concurrency,
                    max_instances_per_benchmark=req.max_instances_per_benchmark,
                    on_phase=_on_phase,
                    on_progress=_on_prog,
                )
                job_rec["status"] = "completed"
                job_rec["finished_at"] = utc_now_iso()
                job_rec["run_id"] = report.run_id

                if req.record_cycle:
                    snap = build_cycle_snapshot_from_artifacts(
                        cfg,
                        cycle_id=current_cycle,
                        version=req.version,
                        run_mode="full",
                        eval_report=report,
                        eval_candidate_id=req.baseline_candidate,
                    )
                    state.cycle_store.append_cycle(snap, event_bus=state.event_bus)

                state.event_bus.emit(
                    stage="m4_eval",
                    event_type="stage_complete",
                    cycle_id=current_cycle,
                    version=req.version,
                    usage=report.total_usage,
                    message=(
                        f"M4 evaluation `{report.run_id}` complete: "
                        + ", ".join(
                            f"{cs.candidate_id}={cs.overall_pass_rate * 100:.1f}%"
                            for cs in report.candidate_summaries
                        )
                    ),
                    payload={"job_id": job_id, "run_id": report.run_id},
                )
            except Exception as exc:
                job_rec["status"] = "failed"
                job_rec["error"] = f"{type(exc).__name__}: {exc}"
                job_rec["finished_at"] = utc_now_iso()
                state.event_bus.emit(
                    stage="m4_eval",
                    event_type="stage_error",
                    cycle_id=current_cycle,
                    version=req.version,
                    message=f"M4 evaluation failed: {exc}",
                    payload={"job_id": job_id, "error": str(exc)},
                )
            finally:
                state.active_stages.discard("m4_eval")

        state.spawn_task(_run())
        return {"job": job_rec}

    @app.post("/api/jobs/export")
    async def api_job_export(req: ExportTrainingRequest) -> dict[str, Any]:
        try:
            manifest, out_dir = export_training_datasets(
                cfg,
                eval_run_ids=req.eval_run_ids,
                export_id=req.export_id,
                min_chosen_score=req.min_chosen_score,
                max_rejected_score=req.max_rejected_score,
                min_score_gap=req.min_score_gap,
                include_source_rejected=req.include_source_rejected,
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        state.event_bus.emit(
            stage="m5_improve",
            event_type="log",
            cycle_id=max(1, len(state.cycle_store.list_cycles())),
            version="training_export",
            message=(
                f"Exported M5 training bundle `{manifest.export_id}`: "
                f"SFT={manifest.sft_count}, DPO={manifest.dpo_count}, Rubric-RL={manifest.rubric_rl_count}"
            ),
            payload={"export_id": manifest.export_id, "output_dir": str(out_dir)},
        )
        return {
            "manifest": manifest.model_dump(),
            "output_dir": str(out_dir),
            "flywheel": load_flywheel_artifacts(cfg),
        }

    @app.post("/api/jobs/improve")
    async def api_job_improve(req: ImproveJobRequest) -> dict[str, Any]:
        try:
            cfg.resolve_api_key(required=True)
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        if req.eval_run_id:
            run_dir = cfg.eval_runs_dir / req.eval_run_id
            if not run_dir.is_dir():
                raise HTTPException(status_code=404, detail=f"Eval run not found: {req.eval_run_id}")
            eval_report = load_eval_run(run_dir)
        else:
            runs = list_eval_runs(cfg.eval_runs_dir)
            if not runs:
                raise HTTPException(status_code=404, detail="No M4 evaluation runs found. Run M4 eval first.")
            eval_report = runs[-1]

        job_id = f"m5imp_{uuid.uuid4().hex[:8]}"
        current_cycle = max(1, len(state.cycle_store.list_cycles()))
        job_rec: dict[str, Any] = {
            "job_id": job_id,
            "stage": "m5_improve",
            "status": "running",
            "baseline_version": req.baseline_version,
            "proposed_version": req.proposed_version,
            "eval_run_id": eval_report.run_id,
            "started_at": utc_now_iso(),
            "finished_at": None,
            "error": None,
        }
        state.jobs[job_id] = job_rec

        async def _run() -> None:
            state.active_stages.add("m5_improve")
            state.event_bus.emit(
                stage="m5_improve",
                event_type="stage_start",
                cycle_id=current_cycle,
                version=req.proposed_version or req.baseline_version,
                message=f"Diagnosing `{eval_report.run_id}` and synthesizing targeted `{req.baseline_version} -> {req.proposed_version or 'next'}` draft...",
                payload={"job_id": job_id},
            )
            try:
                proposal, _prop_path, _prof_path = await generate_improvement_proposal(
                    cfg,
                    eval_report=eval_report,
                    baseline_version=req.baseline_version,
                    proposed_version=req.proposed_version,
                    baseline_candidate_id=req.baseline_candidate_id,
                    target_spec_ids=req.target_spec_ids,
                    max_targets=req.max_targets,
                    model_override=req.model_override,
                    temperature_override=req.temperature_override,
                )
                job_rec["proposal_id"] = proposal.proposal_id
                job_rec["proposed_version"] = proposal.proposed_version
                if req.also_export:
                    exp_manifest, _exp_dir = export_training_datasets(
                        cfg,
                        eval_reports=[eval_report],
                    )
                    job_rec["export_id"] = exp_manifest.export_id

                job_rec["status"] = "completed"
                job_rec["finished_at"] = utc_now_iso()
                state.event_bus.emit(
                    stage="m5_improve",
                    event_type="stage_complete",
                    cycle_id=current_cycle,
                    version=proposal.proposed_version,
                    usage=proposal.usage,
                    message=(
                        f"M5 draft `{proposal.proposed_version}` ready ({len(proposal.proposed_profile.guardrail_patches)} guardrails, "
                        f"{len(proposal.proposed_profile.tool_guidance_patches)} tool patches) — review in Workbench!"
                    ),
                    payload={
                        "job_id": job_id,
                        "proposal_id": proposal.proposal_id,
                        "proposed_version": proposal.proposed_version,
                    },
                )
            except Exception as exc:
                job_rec["status"] = "failed"
                job_rec["error"] = f"{type(exc).__name__}: {exc}"
                job_rec["finished_at"] = utc_now_iso()
                state.event_bus.emit(
                    stage="m5_improve",
                    event_type="stage_error",
                    cycle_id=current_cycle,
                    version=req.baseline_version,
                    message=f"M5 improvement synthesis failed: {exc}",
                    payload={"job_id": job_id, "error": str(exc)},
                )
            finally:
                state.active_stages.discard("m5_improve")

        state.spawn_task(_run())
        return {"job": job_rec}

    @app.post("/api/jobs/gate")
    async def api_job_gate(req: GateJobRequest) -> dict[str, Any]:
        if not req.from_eval_run_id:
            try:
                cfg.resolve_api_key(required=True)
            except RuntimeError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        job_id = f"m5gate_{uuid.uuid4().hex[:8]}"
        next_cid = state.cycle_store.next_cycle_id()
        cand_ver = req.candidate.replace("profile:", "")
        job_rec: dict[str, Any] = {
            "job_id": job_id,
            "stage": "m5_gate",
            "status": "running",
            "baseline": req.baseline,
            "candidate": req.candidate,
            "started_at": utc_now_iso(),
            "finished_at": None,
            "error": None,
        }
        state.jobs[job_id] = job_rec

        async def _run() -> None:
            state.active_stages.add("m5_gate")
            state.event_bus.emit(
                stage="m5_gate",
                event_type="stage_start",
                cycle_id=next_cid,
                version=cand_ver,
                message=f"Starting M5 Regression Gate: {req.baseline} vs {req.candidate}",
                payload={"job_id": job_id},
            )

            def _on_phase(phase: str, msg: str) -> None:
                state.event_bus.emit(
                    stage="m4_eval",
                    event_type="log",
                    cycle_id=next_cid,
                    version=cand_ver,
                    message=f"[Gate/{phase}] {msg}",
                    payload={"job_id": job_id},
                )

            def _on_prog(phase: str, cur: int, tot: int, msg: str, u: Optional[TokenUsage]) -> None:
                state.event_bus.emit(
                    stage="m4_eval",
                    event_type="progress",
                    cycle_id=next_cid,
                    version=cand_ver,
                    current=cur,
                    total=tot,
                    usage=u,
                    message=f"[Gate/{phase}] {msg}",
                    payload={"job_id": job_id},
                )

            try:
                gate, eval_report, _gate_dir = await run_regression_gate(
                    cfg,
                    baseline_spec=req.baseline,
                    candidate_spec=req.candidate,
                    target_spec_ids=req.target_spec_ids,
                    fixed_benchmark_ids=req.fixed_benchmark_ids,
                    dynamic_benchmark_ids=req.dynamic_benchmark_ids,
                    from_eval_run_id=req.from_eval_run_id,
                    concurrency=req.concurrency,
                    judge_limit=req.judge_limit,
                    max_instances_per_benchmark=req.max_instances_per_benchmark,
                    on_phase=_on_phase,
                    on_progress=_on_prog,
                )
                job_rec["gate_id"] = gate.gate_id
                job_rec["gate_status"] = gate.gate_status

                if req.export_training:
                    exp_manifest, _exp_dir = export_training_datasets(
                        cfg,
                        eval_reports=[eval_report],
                        export_id=f"gate_{gate.gate_id}",
                    )
                    job_rec["export_id"] = exp_manifest.export_id

                if req.record_cycle:
                    snap = build_cycle_snapshot_from_artifacts(
                        cfg,
                        cycle_id=state.cycle_store.next_cycle_id(),
                        version=gate.candidate_version,
                        run_mode=req.run_mode,
                        optimization_summary=gate.summary,
                        eval_report=eval_report,
                        eval_candidate_id=gate.candidate_candidate_id,
                    )
                    snap.gate_status = gate.gate_status
                    state.cycle_store.append_cycle(snap, event_bus=state.event_bus)

                job_rec["status"] = "completed"
                job_rec["finished_at"] = utc_now_iso()
                state.event_bus.emit(
                    stage="m5_gate",
                    event_type="stage_complete",
                    cycle_id=next_cid,
                    version=gate.candidate_version,
                    usage=gate.total_usage,
                    message=gate.summary,
                    payload={"job_id": job_id, "gate_id": gate.gate_id, "gate_status": gate.gate_status},
                )
            except Exception as exc:
                job_rec["status"] = "failed"
                job_rec["error"] = f"{type(exc).__name__}: {exc}"
                job_rec["finished_at"] = utc_now_iso()
                state.event_bus.emit(
                    stage="m5_gate",
                    event_type="stage_error",
                    cycle_id=next_cid,
                    version=cand_ver,
                    message=f"M5 Regression Gate failed: {exc}",
                    payload={"job_id": job_id, "error": str(exc)},
                )
            finally:
                state.active_stages.discard("m5_gate")

        state.spawn_task(_run())
        return {"job": job_rec}

    @app.post("/api/jobs/run-cycle")
    async def api_job_run_cycle(req: RunCycleJobRequest) -> dict[str, Any]:
        try:
            cfg.resolve_api_key(required=True)
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        profile = load_agent_profile(cfg.agents_dir, req.version)
        if profile is None:
            raise HTTPException(
                status_code=404,
                detail=f"AgentProfile `{req.version}` not found. Save the draft profile first.",
            )

        job_id = f"cycle_{uuid.uuid4().hex[:8]}"
        next_cid = state.cycle_store.next_cycle_id()
        job_rec: dict[str, Any] = {
            "job_id": job_id,
            "stage": "m5_gate",
            "status": "running",
            "cycle_id": next_cid,
            "version": req.version,
            "parent_version": req.parent_version,
            "mode": req.mode,
            "started_at": utc_now_iso(),
            "finished_at": None,
            "error": None,
        }
        state.jobs[job_id] = job_rec

        async def _run() -> None:
            state.active_stages.add("m5_gate")
            try:
                res = await run_flywheel_cycle(
                    cfg,
                    version=req.version,
                    parent_version=req.parent_version,
                    run_mode=req.mode,
                    custom_task_ids=req.task_ids,
                    mine_query=req.mine_query,
                    mine_spec_id=req.mine_spec_id,
                    target_spec_ids=req.target_spec_ids,
                    concurrency=req.concurrency,
                    judge_limit=req.judge_limit,
                    max_instances_per_benchmark=req.max_instances_per_benchmark,
                    skip_m1=req.skip_m1,
                    skip_m2_m3=req.skip_m2_m3,
                    auto_draft_next=req.auto_draft_next,
                    cycle_id=next_cid,
                    event_bus=state.event_bus,
                    cycle_store=state.cycle_store,
                )
                job_rec["status"] = "completed"
                job_rec["finished_at"] = utc_now_iso()
                job_rec["gate_status"] = res["gate_report"]["gate_status"]
                job_rec["gate_id"] = res["gate_report"]["gate_id"]
                job_rec["export_id"] = res["export_manifest"]["export_id"]
            except Exception as exc:
                job_rec["status"] = "failed"
                job_rec["error"] = f"{type(exc).__name__}: {exc}"
                job_rec["finished_at"] = utc_now_iso()
                state.event_bus.emit(
                    stage="m5_gate",
                    event_type="stage_error",
                    cycle_id=next_cid,
                    version=req.version,
                    message=f"Cycle #{next_cid} failed: {exc}",
                    payload={"job_id": job_id, "error": str(exc)},
                )
            finally:
                state.active_stages.discard("m5_gate")

        state.spawn_task(_run())
        return {"job": job_rec}

    return app
