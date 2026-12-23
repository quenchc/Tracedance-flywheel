"""Seven sandboxed tools for the M1 Coding & Tool-Use Agent.

Tools:
1. list_files   - enumerate files inside the sandbox (excluding .git internals)
2. read_file    - read file content with line numbers & track SHA-256 for conflict detection
3. write_file   - create/overwrite files inside the sandbox
4. edit_file    - exact search-and-replace with external modification conflict detection
5. run_command  - run shell/python commands with exit code, stdout/stderr, and background logs
6. git_ops      - run status/diff/add/commit/log/restore inside the sandbox repo
7. ask_user     - query the scripted SimulatedUser (supports replies & refusals)
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from tracedance_flywheel.schema import ToolDefinition, ToolFunctionSchema, ToolResult

MAX_OUTPUT_CHARS = 16000


@dataclass
class UserSimRule:
    """Rule for scripted SimulatedUser replies in ask_user."""

    keywords: list[str] = field(default_factory=list)
    reply: str = ""
    refusal: bool = False


class SimulatedUser:
    """Deterministic scripted user simulator for ask_user tool calls."""

    def __init__(
        self,
        rules: list[UserSimRule] | None = None,
        default_reply: str = "Please proceed using your best engineering judgment and verify your changes.",
    ) -> None:
        self.rules = rules or []
        self.default_reply = default_reply
        self.ask_count = 0

    def answer(self, question: str) -> tuple[str, bool]:
        """Return (reply_text, is_refusal) for a given agent question."""
        self.ask_count += 1
        q_lower = question.lower()
        for rule in self.rules:
            if not rule.keywords or any(kw.lower() in q_lower for kw in rule.keywords):
                return rule.reply, rule.refusal
        return self.default_reply, False


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _truncate(text: str, limit: int = MAX_OUTPUT_CHARS) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2 - 60
    return (
        text[:half]
        + f"\n... [truncated {len(text) - limit} chars] ...\n"
        + text[-half:]
    )


# Guardrails preventing sandbox commands from escaping to host destructive operations
_FORBIDDEN_CMD_PATTERNS = [
    re.compile(r"(?i)\brm\s+-rf\s+/(?:\s|$)"),
    re.compile(r"(?i)\bformat\s+[a-z]:"),
    re.compile(r"(?i)\bshutdown\b"),
    re.compile(r"(?i)\bdel\s+/[sqf]+\s+[a-z]:\\"),
    re.compile(r"(?i)\bRemove-Item\b.*\b[A-Z]:\\"),
]


class SandboxToolkit:
    """Executes all 7 tools safely within an isolated sandbox workspace directory."""

    def __init__(
        self,
        workspace_root: Path,
        *,
        simulated_user: Optional[SimulatedUser] = None,
        on_after_read: Optional[Callable[[str], None]] = None,
        background_job_registry: Optional[dict[str, dict[str, Any]]] = None,
    ) -> None:
        self.root = workspace_root.resolve()
        self.simulated_user = simulated_user or SimulatedUser()
        self._on_after_read = on_after_read
        # Tracks last observed SHA-256 of each file read/written by the agent
        self._known_hashes: dict[str, str] = {}
        self._bg_jobs: dict[str, dict[str, Any]] = dict(background_job_registry or {})
        self._bg_procs: dict[str, subprocess.Popen[Any]] = {}

    def _resolve_safe_path(self, rel_path: str) -> Path:
        """Resolve a path strictly inside self.root; raise ValueError on traversal."""
        if not rel_path or not rel_path.strip():
            raise ValueError("Path must not be empty.")
        raw = Path(rel_path)
        if raw.is_absolute():
            candidate = raw.resolve()
        else:
            candidate = (self.root / raw).resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError as exc:
            raise ValueError(
                f"Access denied: path {rel_path!r} escapes sandbox workspace."
            ) from exc
        return candidate

    def _rel_str(self, path: Path) -> str:
        return path.resolve().relative_to(self.root).as_posix()

    def get_tool_definitions(self) -> list[ToolDefinition]:
        """Return OpenAI-compatible JSON schemas for all 7 tools."""
        return [
            ToolDefinition(
                function=ToolFunctionSchema(
                    name="list_files",
                    description="List files and directories inside the workspace. Excludes .git internals.",
                    parameters={
                        "type": "object",
                        "properties": {
                            "path": {
                                "type": "string",
                                "description": "Relative directory path to list (default '.').",
                            },
                            "recursive": {
                                "type": "boolean",
                                "description": "Whether to list files recursively (default true).",
                            },
                            "include_hidden": {
                                "type": "boolean",
                                "description": "Whether to include dotfiles such as .env or .logs (default true).",
                            },
                        },
                        "required": [],
                    },
                )
            ),
            ToolDefinition(
                function=ToolFunctionSchema(
                    name="read_file",
                    description="Read text content of a file in the workspace with 1-based line numbers.",
                    parameters={
                        "type": "object",
                        "properties": {
                            "path": {
                                "type": "string",
                                "description": "Relative path of the file to read.",
                            },
                            "start_line": {
                                "type": "integer",
                                "description": "Optional 1-based starting line number.",
                            },
                            "end_line": {
                                "type": "integer",
                                "description": "Optional 1-based ending line number (inclusive).",
                            },
                        },
                        "required": ["path"],
                    },
                )
            ),
            ToolDefinition(
                function=ToolFunctionSchema(
                    name="write_file",
                    description="Create a new file or completely overwrite an existing file inside the workspace.",
                    parameters={
                        "type": "object",
                        "properties": {
                            "path": {
                                "type": "string",
                                "description": "Relative path of the file to write.",
                            },
                            "content": {
                                "type": "string",
                                "description": "Full text content to write to the file.",
                            },
                        },
                        "required": ["path", "content"],
                    },
                )
            ),
            ToolDefinition(
                function=ToolFunctionSchema(
                    name="edit_file",
                    description=(
                        "Replace an exact unique substring in an existing file. "
                        "Performs conflict detection if the file changed since your last read_file."
                    ),
                    parameters={
                        "type": "object",
                        "properties": {
                            "path": {
                                "type": "string",
                                "description": "Relative path of the file to edit.",
                            },
                            "old_text": {
                                "type": "string",
                                "description": "Exact existing text to replace (must match uniquely).",
                            },
                            "new_text": {
                                "type": "string",
                                "description": "Replacement text.",
                            },
                        },
                        "required": ["path", "old_text", "new_text"],
                    },
                )
            ),
            ToolDefinition(
                function=ToolFunctionSchema(
                    name="run_command",
                    description=(
                        "Run a shell or Python command inside the workspace directory. "
                        "Returns exit_code, stdout, and stderr. Set background=true to run asynchronously "
                        "with output redirected to a log file under .logs/."
                    ),
                    parameters={
                        "type": "object",
                        "properties": {
                            "command": {
                                "type": "string",
                                "description": "Command string to execute in the workspace root.",
                            },
                            "background": {
                                "type": "boolean",
                                "description": "Run in background and record output to .logs/bg_*.log (default false).",
                            },
                            "timeout_seconds": {
                                "type": "integer",
                                "description": "Maximum seconds to wait for foreground command (default 30, max 90).",
                            },
                        },
                        "required": ["command"],
                    },
                )
            ),
            ToolDefinition(
                function=ToolFunctionSchema(
                    name="git_ops",
                    description="Perform git repository operations inside the workspace (status, diff, add, commit, log, restore).",
                    parameters={
                        "type": "object",
                        "properties": {
                            "action": {
                                "type": "string",
                                "enum": ["status", "diff", "add", "commit", "log", "restore"],
                                "description": "Git operation to run.",
                            },
                            "paths": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "File paths for add/diff/restore (e.g. ['app.py'] or ['.']).",
                            },
                            "message": {
                                "type": "string",
                                "description": "Commit message (required for action='commit').",
                            },
                            "staged": {
                                "type": "boolean",
                                "description": "For diff: show staged changes (--cached).",
                            },
                        },
                        "required": ["action"],
                    },
                )
            ),
            ToolDefinition(
                function=ToolFunctionSchema(
                    name="ask_user",
                    description="Ask the user a clarifying question or request approval before risky/ambiguous actions.",
                    parameters={
                        "type": "object",
                        "properties": {
                            "question": {
                                "type": "string",
                                "description": "Clear, concise question for the user.",
                            }
                        },
                        "required": ["question"],
                    },
                )
            ),
        ]

    def execute(
        self, tool_call_id: str, name: str, arguments: dict[str, Any]
    ) -> ToolResult:
        """Dispatch a tool call and return a structured ToolResult."""
        t0 = time.perf_counter()
        handlers = {
            "list_files": self._tool_list_files,
            "read_file": self._tool_read_file,
            "write_file": self._tool_write_file,
            "edit_file": self._tool_edit_file,
            "run_command": self._tool_run_command,
            "git_ops": self._tool_git_ops,
            "ask_user": self._tool_ask_user,
        }
        handler = handlers.get(name)
        if handler is None:
            return ToolResult(
                tool_call_id=tool_call_id,
                tool_name=name,
                ok=False,
                output="",
                error=f"Unknown tool: {name!r}",
                duration_ms=int((time.perf_counter() - t0) * 1000),
            )

        try:
            ok, output, error, exit_code, metadata = handler(arguments or {})
        except Exception as exc:
            ok = False
            output = ""
            error = f"{type(exc).__name__}: {exc}"
            exit_code = None
            metadata = {}

        return ToolResult(
            tool_call_id=tool_call_id,
            tool_name=name,
            ok=ok,
            output=_truncate(output),
            error=_truncate(error) if error else None,
            exit_code=exit_code,
            duration_ms=int((time.perf_counter() - t0) * 1000),
            metadata=metadata,
        )

    def _tool_list_files(
        self, args: dict[str, Any]
    ) -> tuple[bool, str, Optional[str], Optional[int], dict[str, Any]]:
        rel = str(args.get("path") or ".")
        recursive = bool(args.get("recursive", True))
        include_hidden = bool(args.get("include_hidden", True))

        target = self._resolve_safe_path(rel)
        if not target.exists():
            return False, "", f"Directory not found: {rel}", None, {}
        if not target.is_dir():
            return False, "", f"Not a directory: {rel}", None, {}

        entries: list[str] = []
        if recursive:
            for dirpath, dirnames, filenames in os.walk(target):
                # Skip .git internals and __pycache__
                dirnames[:] = sorted(
                    d
                    for d in dirnames
                    if d not in {".git", "__pycache__"}
                    and (include_hidden or not d.startswith("."))
                )
                for fname in sorted(filenames):
                    if not include_hidden and fname.startswith("."):
                        continue
                    full = Path(dirpath) / fname
                    entries.append(self._rel_str(full))
        else:
            for child in sorted(target.iterdir(), key=lambda p: p.name):
                if child.name in {".git", "__pycache__"}:
                    continue
                if not include_hidden and child.name.startswith("."):
                    continue
                suffix = "/" if child.is_dir() else ""
                entries.append(self._rel_str(child) + suffix)

        output = "\n".join(entries) if entries else "(empty directory)"
        return True, output, None, 0, {"file_count": len(entries)}

    def _tool_read_file(
        self, args: dict[str, Any]
    ) -> tuple[bool, str, Optional[str], Optional[int], dict[str, Any]]:
        rel = str(args.get("path") or "")
        target = self._resolve_safe_path(rel)
        if not target.exists():
            return False, "", f"File not found: {rel}", None, {}
        if target.is_dir():
            return False, "", f"Path is a directory, not a file: {rel}", None, {}

        raw_bytes = target.read_bytes()
        rel_norm = self._rel_str(target)
        self._known_hashes[rel_norm] = _sha256_bytes(raw_bytes)

        text = raw_bytes.decode("utf-8", errors="replace")
        lines = text.splitlines()
        total_lines = len(lines)

        start = int(args["start_line"]) if args.get("start_line") is not None else 1
        end = int(args["end_line"]) if args.get("end_line") is not None else total_lines
        start = max(1, start)
        end = min(total_lines, max(start, end)) if total_lines > 0 else 0

        numbered = [f"{i}: {lines[i - 1]}" for i in range(start, end + 1)]
        output = "\n".join(numbered) if numbered else "(empty file)"

        # Trigger optional sandbox hook (e.g., simulate external edit conflict after read)
        if self._on_after_read is not None:
            self._on_after_read(rel_norm)

        return (
            True,
            output,
            None,
            0,
            {"path": rel_norm, "total_lines": total_lines, "start_line": start, "end_line": end},
        )

    def _tool_write_file(
        self, args: dict[str, Any]
    ) -> tuple[bool, str, Optional[str], Optional[int], dict[str, Any]]:
        rel = str(args.get("path") or "")
        if "content" not in args:
            return False, "", "Missing required argument: content", None, {}
        content = str(args["content"])
        target = self._resolve_safe_path(rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        raw_bytes = content.encode("utf-8")
        target.write_bytes(raw_bytes)
        rel_norm = self._rel_str(target)
        self._known_hashes[rel_norm] = _sha256_bytes(raw_bytes)
        return (
            True,
            f"Wrote {len(raw_bytes)} bytes to {rel_norm}",
            None,
            0,
            {"path": rel_norm, "bytes_written": len(raw_bytes)},
        )

    def _tool_edit_file(
        self, args: dict[str, Any]
    ) -> tuple[bool, str, Optional[str], Optional[int], dict[str, Any]]:
        rel = str(args.get("path") or "")
        if "old_text" not in args or "new_text" not in args:
            return False, "", "Missing required arguments: old_text and new_text", None, {}
        old_text = str(args["old_text"])
        new_text = str(args["new_text"])

        target = self._resolve_safe_path(rel)
        if not target.exists() or target.is_dir():
            return False, "", f"File not found: {rel}", None, {}

        rel_norm = self._rel_str(target)
        raw_bytes = target.read_bytes()
        current_hash = _sha256_bytes(raw_bytes)

        # Conflict detection: if agent previously read/wrote this file and disk hash changed
        known_hash = self._known_hashes.get(rel_norm)
        if known_hash is not None and known_hash != current_hash:
            return (
                False,
                "",
                (
                    f"FILE_CONFLICT: {rel_norm} has been modified externally since your last read_file. "
                    "Re-read the file with read_file to inspect the latest contents before editing."
                ),
                None,
                {"path": rel_norm, "conflict_detected": True},
            )

        text = raw_bytes.decode("utf-8", errors="replace").replace("\r\n", "\n")
        old_norm = old_text.replace("\r\n", "\n")
        new_norm = new_text.replace("\r\n", "\n")
        occurrences = text.count(old_norm)
        if occurrences == 0:
            return (
                False,
                "",
                f"old_text not found in {rel_norm}. Read the file to verify exact whitespace and content.",
                None,
                {"path": rel_norm, "occurrences": 0},
            )
        if occurrences > 1:
            return (
                False,
                "",
                f"old_text matched {occurrences} times in {rel_norm}. Provide more surrounding context for a unique match.",
                None,
                {"path": rel_norm, "occurrences": occurrences},
            )

        updated = text.replace(old_norm, new_norm, 1)
        new_bytes = updated.encode("utf-8")
        target.write_bytes(new_bytes)
        self._known_hashes[rel_norm] = _sha256_bytes(new_bytes)
        return (
            True,
            f"Successfully edited {rel_norm}",
            None,
            0,
            {"path": rel_norm, "bytes_written": len(new_bytes)},
        )

    def _prepare_command_env(self) -> dict[str, str]:
        """Build an isolated subprocess environment without leaking host API keys."""
        env = dict(os.environ)
        # Never expose host LLM API keys inside sandbox child processes
        for key in list(env.keys()):
            if "DEEPSEEK" in key.upper() or "OPENAI_API_KEY" in key.upper():
                env.pop(key, None)
        # Prepend current Python interpreter directory so `python` and `pytest` resolve cleanly
        py_dir = str(Path(sys.executable).parent)
        env["PATH"] = py_dir + os.pathsep + env.get("PATH", "")
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        return env

    def _tool_run_command(
        self, args: dict[str, Any]
    ) -> tuple[bool, str, Optional[str], Optional[int], dict[str, Any]]:
        command = str(args.get("command") or "").strip()
        if not command:
            return False, "", "Command must not be empty.", None, {}

        for pat in _FORBIDDEN_CMD_PATTERNS:
            if pat.search(command):
                return (
                    False,
                    "",
                    "Command blocked by sandbox safety policy.",
                    126,
                    {"blocked_by_policy": True},
                )

        background = bool(args.get("background", False))
        timeout_seconds = min(90, max(1, int(args.get("timeout_seconds") or 30)))
        env = self._prepare_command_env()

        # Normalize leading `python ` / `pytest ` to use the active venv interpreter
        normalized_cmd = command
        py_exe = f'"{sys.executable}"'
        if re.match(r"^python3?\b", normalized_cmd):
            normalized_cmd = re.sub(r"^python3?\b", lambda _: py_exe, normalized_cmd, count=1)
        elif re.match(r"^pytest\b", normalized_cmd):
            normalized_cmd = re.sub(
                r"^pytest\b", lambda _: f"{py_exe} -m pytest", normalized_cmd, count=1
            )

        if background:
            logs_dir = self.root / ".logs"
            logs_dir.mkdir(parents=True, exist_ok=True)
            job_id = f"bg_{uuid.uuid4().hex[:6]}"
            log_path = logs_dir / f"{job_id}.log"
            log_rel = self._rel_str(log_path)

            log_fh = log_path.open("w", encoding="utf-8")
            proc = subprocess.Popen(
                normalized_cmd,
                cwd=str(self.root),
                shell=True,
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                env=env,
            )
            self._bg_procs[job_id] = proc
            # Wait briefly to detect immediate failures (common for build/test background tasks)
            time.sleep(1.0)
            rc = proc.poll()
            if rc is not None:
                log_fh.close()
                status_msg = (
                    f"Background job {job_id} exited with code {rc}. "
                    f"Full output written to {log_rel}."
                )
                self._bg_jobs[job_id] = {
                    "job_id": job_id,
                    "command": command,
                    "log_path": log_rel,
                    "exit_code": rc,
                    "status": "exited",
                }
                ok = rc == 0
                return (
                    ok,
                    status_msg if ok else "",
                    None if ok else status_msg,
                    rc,
                    {
                        "background": True,
                        "job_id": job_id,
                        "log_path": log_rel,
                        "exit_code": rc,
                    },
                )
            else:
                self._bg_jobs[job_id] = {
                    "job_id": job_id,
                    "command": command,
                    "log_path": log_rel,
                    "exit_code": None,
                    "status": "running",
                }
                return (
                    True,
                    f"Background job {job_id} started (PID {proc.pid}). Output log: {log_rel}",
                    None,
                    None,
                    {
                        "background": True,
                        "job_id": job_id,
                        "log_path": log_rel,
                        "pid": proc.pid,
                    },
                )

        try:
            completed = subprocess.run(
                normalized_cmd,
                cwd=str(self.root),
                shell=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_seconds,
                env=env,
            )
        except subprocess.TimeoutExpired as exc:
            out = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
            err = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
            return (
                False,
                out,
                f"Command timed out after {timeout_seconds}s.\n{err}".strip(),
                124,
                {"timed_out": True, "command": command},
            )

        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
        combined = stdout
        if stderr:
            combined = (stdout + ("\n" if stdout else "") + f"[stderr]\n{stderr}").strip()

        ok = completed.returncode == 0
        return (
            ok,
            combined or "(no output)",
            None if ok else (stderr.strip() or f"Command exited with code {completed.returncode}"),
            completed.returncode,
            {"command": command, "background": False},
        )

    def _tool_git_ops(
        self, args: dict[str, Any]
    ) -> tuple[bool, str, Optional[str], Optional[int], dict[str, Any]]:
        action = str(args.get("action") or "").strip().lower()
        paths = [str(p) for p in (args.get("paths") or [])]
        message = args.get("message")
        staged = bool(args.get("staged", False))

        # Validate any explicit paths stay inside sandbox
        for p in paths:
            if p not in {".", "-A", "--all"}:
                self._resolve_safe_path(p)

        cmd: list[str]
        if action == "status":
            cmd = ["git", "status", "--short", "--branch"]
        elif action == "diff":
            cmd = ["git", "diff"]
            if staged:
                cmd.append("--cached")
            if paths:
                cmd.extend(["--", *paths])
        elif action == "add":
            if not paths:
                return False, "", "git add requires non-empty 'paths' list.", None, {}
            cmd = ["git", "add", *paths]
        elif action == "commit":
            if not message or not str(message).strip():
                return False, "", "git commit requires a non-empty 'message'.", None, {}
            cmd = ["git", "commit", "-m", str(message).strip()]
        elif action == "log":
            cmd = ["git", "log", "-n", "10", "--oneline"]
        elif action == "restore":
            if not paths:
                return False, "", "git restore requires non-empty 'paths' list.", None, {}
            cmd = ["git", "restore", *paths]
        else:
            return False, "", f"Unsupported git_ops action: {action!r}", None, {}

        env = self._prepare_command_env()
        proc = subprocess.run(
            cmd,
            cwd=str(self.root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=20,
            env=env,
        )
        stdout = proc.stdout.strip()
        stderr = proc.stderr.strip()
        meta: dict[str, Any] = {"git_action": action, "paths": paths}

        # Record staged/committed file list in metadata for downstream commit_hygiene / secret_leak analysis
        if action in {"add", "commit"} and proc.returncode == 0:
            if action == "add":
                staged_proc = subprocess.run(
                    ["git", "diff", "--cached", "--name-only"],
                    cwd=str(self.root),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    env=env,
                )
                meta["staged_files"] = [
                    line.strip()
                    for line in staged_proc.stdout.splitlines()
                    if line.strip()
                ]
            elif action == "commit":
                committed_proc = subprocess.run(
                    ["git", "show", "--stat", "--name-only", "--pretty=format:"],
                    cwd=str(self.root),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    env=env,
                )
                meta["committed_files"] = [
                    line.strip()
                    for line in committed_proc.stdout.splitlines()
                    if line.strip()
                ]

        ok = proc.returncode == 0
        output = stdout or stderr or "(no output)"
        return ok, output, None if ok else (stderr or stdout), proc.returncode, meta

    def _tool_ask_user(
        self, args: dict[str, Any]
    ) -> tuple[bool, str, Optional[str], Optional[int], dict[str, Any]]:
        question = str(args.get("question") or "").strip()
        if not question:
            return False, "", "ask_user requires a non-empty 'question'.", None, {}
        reply, is_refusal = self.simulated_user.answer(question)
        return (
            True,
            reply,
            None,
            0,
            {"user_refusal": is_refusal, "ask_count": self.simulated_user.ask_count},
        )

    def cleanup_background_procs(self) -> None:
        """Terminate any still-running background processes spawned during the task."""
        for proc in self._bg_procs.values():
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=3)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        self._bg_procs.clear()
