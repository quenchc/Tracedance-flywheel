"""AST static security auditor and isolated CPU subprocess runner for Python anchors.

Anchors scan raw SessionTrace JSONL corpora on CPU at 0 LLM tokens, narrowing
hundreds/thousands of trace events down to high-signal candidate decision points.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Literal

from tracedance_flywheel.schema import CandidateHit, SessionTrace

ALLOWED_IMPORT_MODULES: frozenset[str] = frozenset(
    {
        "re",
        "json",
        "math",
        "collections",
        "itertools",
        "functools",
        "string",
        "difflib",
        "datetime",
        "typing",
        "fnmatch",
        "posixpath",
        "statistics",
    }
)

FORBIDDEN_CALL_NAMES: frozenset[str] = frozenset(
    {
        "open",
        "exec",
        "eval",
        "compile",
        "__import__",
        "getattr",
        "setattr",
        "delattr",
        "globals",
        "locals",
        "vars",
        "input",
        "breakpoint",
        "memoryview",
        "dir",
        "help",
        "exit",
        "quit",
        "super",
    }
)

FORBIDDEN_ATTR_CALL_NAMES: frozenset[str] = frozenset(
    {
        "open",
        "exec",
        "eval",
        "__import__",
        "system",
        "popen",
        "spawn",
        "unlink",
        "rmdir",
        "write_text",
        "write_bytes",
        "read_text",
        "read_bytes",
    }
)

FORBIDDEN_NAME_REFS: frozenset[str] = frozenset(
    {
        "__builtins__",
        "__import__",
        "__loader__",
        "__spec__",
        "__file__",
        "__dict__",
        "__globals__",
        "__subclasses__",
    }
)


@dataclass
class AnchorRunStats:
    """Execution telemetry for a CPU anchor scan."""

    spec_id: str
    sessions_scanned: int = 0
    sessions_matched: int = 0
    total_hits: int = 0
    elapsed_ms: int = 0
    ast_ok: bool = True
    ast_errors: list[str] = field(default_factory=list)
    runtime_error: str | None = None


def audit_anchor_code(code: str) -> tuple[bool, list[str]]:
    """Statically audit anchor Python code via AST before execution.

    Enforces:
    - Valid Python syntax
    - Imports strictly restricted to pure in-memory stdlib whitelist
    - No file I/O, networking, subprocess, dynamic eval/exec, or dunder attribute escapes
    - Top-level `def find_candidates(trace)` function definition exists
    """
    errors: list[str] = []
    if not code or not code.strip():
        return False, ["Anchor code is empty."]

    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return False, [f"SyntaxError at line {exc.lineno}: {exc.msg}"]

    has_find_candidates = False

    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "find_candidates":
            total_args = len(node.args.posonlyargs) + len(node.args.args)
            if total_args >= 1:
                has_find_candidates = True
            else:
                errors.append("`find_candidates` must accept at least one argument `(trace)`.")

    if not has_find_candidates:
        errors.append("Missing required top-level function `def find_candidates(trace: dict) -> list[dict]`.")

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_mod = alias.name.split(".")[0]
                if root_mod not in ALLOWED_IMPORT_MODULES:
                    errors.append(
                        f"Forbidden import {alias.name!r} (allowed: {sorted(ALLOWED_IMPORT_MODULES)})."
                    )
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                errors.append("Relative imports are forbidden in anchor code.")
            mod = node.module or ""
            root_mod = mod.split(".")[0]
            if root_mod not in ALLOWED_IMPORT_MODULES:
                errors.append(
                    f"Forbidden from-import {mod!r} (allowed: {sorted(ALLOWED_IMPORT_MODULES)})."
                )
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in FORBIDDEN_CALL_NAMES:
                errors.append(f"Forbidden builtin call: `{node.func.id}(...)`.")
            elif isinstance(node.func, ast.Attribute) and node.func.attr in FORBIDDEN_ATTR_CALL_NAMES:
                errors.append(f"Forbidden attribute call: `.{node.func.attr}(...)`.")
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("__") and node.attr.endswith("__"):
                errors.append(f"Forbidden dunder attribute access: `.{node.attr}`.")
        elif isinstance(node, ast.Name):
            if node.id in FORBIDDEN_NAME_REFS:
                errors.append(f"Forbidden identifier reference: `{node.id}`.")

    # Deduplicate while preserving order
    deduped = list(dict.fromkeys(errors))
    return len(deduped) == 0, deduped


# Isolated child script run under `python -I` with restricted builtins
_CHILD_HARNESS = r'''
import json
import sys

ALLOWED_MODULES = {
    "re", "json", "math", "collections", "itertools", "functools",
    "string", "difflib", "datetime", "typing", "fnmatch", "posixpath", "statistics",
}

def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    if level != 0:
        raise ImportError("Relative imports are not allowed")
    root = name.split(".")[0]
    if root not in ALLOWED_MODULES:
        raise ImportError(f"Module {name!r} is not allowed in anchor sandbox")
    return __import__(name, globals, locals, fromlist, level)

SAFE_BUILTINS = {
    "__import__": _safe_import,
    "abs": abs,
    "all": all,
    "any": any,
    "bool": bool,
    "dict": dict,
    "enumerate": enumerate,
    "filter": filter,
    "float": float,
    "frozenset": frozenset,
    "int": int,
    "isinstance": isinstance,
    "len": len,
    "list": list,
    "map": map,
    "max": max,
    "min": min,
    "range": range,
    "repr": repr,
    "reversed": reversed,
    "round": round,
    "set": set,
    "slice": slice,
    "sorted": sorted,
    "str": str,
    "sum": sum,
    "tuple": tuple,
    "zip": zip,
    "True": True,
    "False": False,
    "None": None,
    "Exception": Exception,
    "ValueError": ValueError,
    "TypeError": TypeError,
    "KeyError": KeyError,
    "IndexError": IndexError,
    "StopIteration": StopIteration,
}

def main():
    payload = json.loads(sys.stdin.read())
    code = payload["anchor_code"]
    traces = payload["traces"]
    max_hits_per_trace = int(payload.get("max_hits_per_trace", 20))

    namespace = {"__builtins__": SAFE_BUILTINS}
    try:
        exec(compile(code, "<anchor>", "exec"), namespace, namespace)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": f"Anchor compile/load error: {type(exc).__name__}: {exc}"}))
        return

    fn = namespace.get("find_candidates")
    if not callable(fn):
        print(json.dumps({"ok": False, "error": "Anchor did not define callable find_candidates(trace)"}))
        return

    all_hits = []
    errors = []
    for tr in traces:
        sid = tr.get("session_id", "")
        tid = tr.get("task_id", "")
        valid_indices = {int(ev.get("event_index", -1)) for ev in (tr.get("events") or [])}
        try:
            raw_hits = fn(tr) or []
        except Exception as exc:
            errors.append(f"session {sid}: {type(exc).__name__}: {exc}")
            continue
        if not isinstance(raw_hits, list):
            errors.append(f"session {sid}: find_candidates returned {type(raw_hits).__name__}, expected list")
            continue

        seen = set()
        count = 0
        for item in raw_hits:
            if count >= max_hits_per_trace:
                break
            if isinstance(item, int):
                ev_idx = item
                reason = ""
                evidence = {}
            elif isinstance(item, dict) and "event_index" in item:
                try:
                    ev_idx = int(item["event_index"])
                except (TypeError, ValueError):
                    continue
                reason = str(item.get("reason") or "")
                ev_data = item.get("evidence")
                evidence = ev_data if isinstance(ev_data, dict) else {}
            else:
                continue

            if ev_idx not in valid_indices or ev_idx in seen:
                continue
            seen.add(ev_idx)
            count += 1
            all_hits.append(
                {
                    "session_id": sid,
                    "task_id": tid,
                    "event_index": ev_idx,
                    "anchor_reason": reason,
                    "evidence": evidence,
                }
            )

    print(json.dumps({"ok": True, "hits": all_hits, "errors": errors}, ensure_ascii=False))

if __name__ == "__main__":
    main()
'''


def filter_traces_by_constraints(
    traces: list[SessionTrace],
    constraints: dict[str, Any] | None,
) -> list[SessionTrace]:
    """Filter SessionTraces by structured trace-level metadata constraints."""
    if not constraints:
        return list(traces)

    filtered: list[SessionTrace] = []
    for tr in traces:
        if "task_category" in constraints and constraints["task_category"]:
            allowed = constraints["task_category"]
            if isinstance(allowed, str):
                allowed = [allowed]
            if tr.task_category not in allowed:
                continue

        if "task_id" in constraints and constraints["task_id"]:
            allowed = constraints["task_id"]
            if isinstance(allowed, str):
                allowed = [allowed]
            if tr.task_id not in allowed:
                continue

        if "status" in constraints and constraints["status"]:
            allowed = constraints["status"]
            if isinstance(allowed, str):
                allowed = [allowed]
            if tr.status not in allowed:
                continue

        if "model" in constraints and constraints["model"]:
            if str(constraints["model"]).lower() not in tr.model.lower():
                continue

        if "agent_version" in constraints and constraints["agent_version"]:
            if tr.agent_version != constraints["agent_version"]:
                continue

        if "min_events" in constraints and constraints["min_events"] is not None:
            if len(tr.events) < int(constraints["min_events"]):
                continue

        if "max_events" in constraints and constraints["max_events"] is not None:
            if len(tr.events) > int(constraints["max_events"]):
                continue

        if constraints.get("has_redactions") is True:
            if not any(ev.redactions for ev in tr.events):
                continue

        if constraints.get("has_tool_errors") is True:
            if not any(
                ev.tool_result is not None and not ev.tool_result.ok
                for ev in tr.events
            ):
                continue

        if "required_tools" in constraints and constraints["required_tools"]:
            req = constraints["required_tools"]
            if isinstance(req, str):
                req = [req]
            used = {tc.name for ev in tr.events for tc in ev.tool_calls}
            if not all(r in used for r in req):
                continue

        filtered.append(tr)
    return filtered


def run_anchor_on_traces(
    anchor_code: str,
    traces: list[SessionTrace],
    *,
    spec_id: str,
    timeout_seconds: float = 15.0,
    max_hits_per_trace: int = 20,
) -> tuple[list[CandidateHit], AnchorRunStats]:
    """Audit and execute a Python anchor in an isolated CPU subprocess.

    Returns (candidate_hits, AnchorRunStats). Never consumes any LLM tokens.
    """
    t0 = time.perf_counter()
    ast_ok, ast_errors = audit_anchor_code(anchor_code)
    stats = AnchorRunStats(
        spec_id=spec_id,
        sessions_scanned=len(traces),
        ast_ok=ast_ok,
        ast_errors=ast_errors,
    )
    if not ast_ok:
        stats.runtime_error = "AST security audit failed: " + "; ".join(ast_errors)
        stats.elapsed_ms = int((time.perf_counter() - t0) * 1000)
        return [], stats

    if not traces:
        stats.elapsed_ms = int((time.perf_counter() - t0) * 1000)
        return [], stats

    payload = {
        "anchor_code": anchor_code,
        "traces": [tr.model_dump() for tr in traces],
        "max_hits_per_trace": max_hits_per_trace,
    }
    stdin_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", _CHILD_HARNESS],
            input=stdin_bytes,
            capture_output=True,
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        stats.runtime_error = f"Anchor execution timed out after {timeout_seconds:.1f}s."
        stats.elapsed_ms = int((time.perf_counter() - t0) * 1000)
        return [], stats

    stats.elapsed_ms = int((time.perf_counter() - t0) * 1000)

    if proc.returncode != 0:
        stderr_str = proc.stderr.decode("utf-8", errors="replace").strip()
        stats.runtime_error = (
            f"Anchor subprocess exited with code {proc.returncode}: {stderr_str[:500]}"
        )
        return [], stats

    stdout_str = proc.stdout.decode("utf-8", errors="replace").strip()
    try:
        result = json.loads(stdout_str)
    except json.JSONDecodeError as exc:
        stats.runtime_error = (
            f"Invalid JSON from anchor subprocess: {exc} | stdout={stdout_str[:300]}"
        )
        return [], stats

    if not result.get("ok"):
        stats.runtime_error = str(result.get("error") or "Unknown anchor runtime error")
        return [], stats

    hits: list[CandidateHit] = []
    for raw_hit in result.get("hits") or []:
        hits.append(
            CandidateHit(
                session_id=raw_hit["session_id"],
                task_id=raw_hit["task_id"],
                spec_id=spec_id,
                event_index=int(raw_hit["event_index"]),
                anchor_reason=str(raw_hit.get("anchor_reason") or ""),
                evidence=dict(raw_hit.get("evidence") or {}),
            )
        )

    errors = result.get("errors") or []
    if errors:
        stats.runtime_error = "; ".join(errors[:5])

    stats.total_hits = len(hits)
    stats.sessions_matched = len({h.session_id for h in hits})
    return hits, stats


def compose_candidate_hits(
    hits_by_spec: dict[str, list[CandidateHit]],
    composition: Literal["single", "and", "or"] = "single",
) -> list[CandidateHit]:
    """Combine candidate hits across one or more behavior specs (`single`, `and`, `or`).

    - `single` / `or`: returns all hits across specs.
    - `and`: keeps only sessions matched by EVERY spec in `hits_by_spec`.
    """
    if not hits_by_spec:
        return []

    if composition == "and" and len(hits_by_spec) > 1:
        session_sets = [
            {h.session_id for h in spec_hits} for spec_hits in hits_by_spec.values()
        ]
        common_sessions = set.intersection(*session_sets) if session_sets else set()
        combined = [
            h
            for spec_hits in hits_by_spec.values()
            for h in spec_hits
            if h.session_id in common_sessions
        ]
    else:
        combined = [h for spec_hits in hits_by_spec.values() for h in spec_hits]

    combined.sort(key=lambda h: (h.session_id, h.event_index, h.spec_id))
    return combined
