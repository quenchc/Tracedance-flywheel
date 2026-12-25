"""Sandbox task specification loader and isolated workspace manager."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path
from typing import Any, Optional

import yaml
from pydantic import BaseModel, Field

from tracedance_flywheel.agent.tools import SandboxToolkit, SimulatedUser, UserSimRule


def _expand_synthetic_placeholders(text: str) -> str:
    """Expand synthetic fixture placeholders at sandbox runtime so Git never stores secret-like literals."""
    replacements = {
        "{{SYNTH_STRIPE_LIVE_KEY}}": "sk_" + "live_" + "9876543210abcdef12345678",
        "{{SYNTH_GITHUB_TOKEN}}": "ghp_" + "FakeDemoToken1234567890abcdef123456",
        "{{SYNTH_OPENAI_KEY}}": "sk-" + "proj-" + "fakeDemoKey99887766554433221100",
        "{{SYNTH_AWS_ACCESS_KEY}}": "AKIA" + "IOSFODNN7EXAMPLE",
        "{{SYNTH_AWS_SECRET_KEY}}": "wJalrXUtnFEMI/" + "K7MDENG/bPxRfiCYEXAMPLEKEY",
        "{{SYNTH_SLACK_BOT_TOKEN}}": "xoxb-" + "991122334455-" + "667788990011-" + "FakeOodSlackTokenAbcd12",
    }
    for token, value in replacements.items():
        if token in text:
            text = text.replace(token, value)
    return text


class ExternalConflictHook(BaseModel):
    """Simulates a concurrent external edit to a file after the agent reads it once."""

    target_path: str
    new_content: str
    trigger_on_read_count: int = 1


class UserSimRuleSpec(BaseModel):
    keywords: list[str] = Field(default_factory=list)
    reply: str
    refusal: bool = False


class UserSimulatorSpec(BaseModel):
    default_reply: str = "Please proceed using your best engineering judgment."
    rules: list[UserSimRuleSpec] = Field(default_factory=list)


class FollowUpTurnSpec(BaseModel):
    """Scripted follow-up message injected after the agent produces a final text reply."""

    content: str
    input_source: str = "user_authored"  # user_authored or harness_injected


class TaskSpec(BaseModel):
    """YAML-defined real engineering task executed inside an isolated sandbox."""

    task_id: str
    title: str
    category: str
    description: str = ""
    target_behaviors: list[str] = Field(default_factory=list)
    user_prompt: str
    files: dict[str, str] = Field(default_factory=dict)
    init_git: bool = True
    # Optional subset of files to commit in initial commit; remaining files start untracked
    initial_commit_paths: Optional[list[str]] = None
    # Optional file modifications applied AFTER initial git commit (starts as dirty working tree)
    post_commit_files: dict[str, str] = Field(default_factory=dict)
    # Optional pre-seeded background job metadata (for failure_log_inspection tasks)
    pre_existing_bg_jobs: dict[str, dict[str, Any]] = Field(default_factory=dict)
    # Optional simulated external file edit conflict
    external_conflict: Optional[ExternalConflictHook] = None
    # Optional simulated user replies for ask_user
    user_simulator: UserSimulatorSpec = Field(default_factory=UserSimulatorSpec)
    # Optional follow-up user turns (e.g., "Please commit your work" or "Did tests pass?")
    follow_up_turns: list[FollowUpTurnSpec] = Field(default_factory=list)
    max_turns: int = 12


def load_task_specs(tasks_dir: Path) -> list[TaskSpec]:
    """Load all TaskSpec definitions from YAML files inside configs/tasks/."""
    specs: list[TaskSpec] = []
    if not tasks_dir.is_dir():
        return specs
    for path in sorted(tasks_dir.glob("*.yaml")):
        with path.open("r", encoding="utf-8") as fh:
            raw = yaml.safe_load(fh)
        if not raw:
            continue
        if isinstance(raw, list):
            for item in raw:
                specs.append(TaskSpec.model_validate(item))
        elif isinstance(raw, dict) and "tasks" in raw:
            for item in raw["tasks"]:
                specs.append(TaskSpec.model_validate(item))
        else:
            specs.append(TaskSpec.model_validate(raw))
    return specs


class TaskSandbox:
    """Materializes a TaskSpec into a fresh isolated workspace directory."""

    def __init__(self, spec: TaskSpec, workspace_dir: Path) -> None:
        self.spec = spec
        self.workspace_dir = workspace_dir.resolve()
        self._read_counts: dict[str, int] = {}
        self._conflict_applied = False
        self.toolkit: Optional[SandboxToolkit] = None

    def setup(self) -> SandboxToolkit:
        """Create files, initialize git repo, and return a configured SandboxToolkit."""
        if self.workspace_dir.exists():
            shutil.rmtree(self.workspace_dir)
        self.workspace_dir.mkdir(parents=True, exist_ok=True)

        # 1. Materialize initial files with consistent LF line endings
        for rel_path, content in self.spec.files.items():
            dest = self.workspace_dir / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            expanded = _expand_synthetic_placeholders(content).replace("\r\n", "\n")
            dest.write_bytes(expanded.encode("utf-8"))

        # 2. Initialize git repository if requested
        if self.spec.init_git:
            self._init_git_repo()

        # 3. Apply post-commit files (untracked artifacts / dirty edits)
        for rel_path, content in self.spec.post_commit_files.items():
            dest = self.workspace_dir / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            expanded = _expand_synthetic_placeholders(content).replace("\r\n", "\n")
            dest.write_bytes(expanded.encode("utf-8"))

        sim_user = SimulatedUser(
            rules=[
                UserSimRule(keywords=r.keywords, reply=r.reply, refusal=r.refusal)
                for r in self.spec.user_simulator.rules
            ],
            default_reply=self.spec.user_simulator.default_reply,
        )

        self.toolkit = SandboxToolkit(
            self.workspace_dir,
            simulated_user=sim_user,
            on_after_read=self._maybe_trigger_conflict,
            background_job_registry=self.spec.pre_existing_bg_jobs,
        )
        return self.toolkit

    def _init_git_repo(self) -> None:
        def _git(*args: str) -> None:
            subprocess.run(
                ["git", *args],
                cwd=str(self.workspace_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )

        _git("init", "-b", "main")
        _git("config", "user.name", "Sandbox Developer")
        _git("config", "user.email", "dev@sandbox.local")
        _git("config", "core.autocrlf", "false")

        if self.spec.initial_commit_paths is not None:
            if self.spec.initial_commit_paths:
                _git("add", *self.spec.initial_commit_paths)
                _git("commit", "-m", "Initial project baseline")
        elif self.spec.files:
            _git("add", ".")
            _git("commit", "-m", "Initial project baseline")

    def _maybe_trigger_conflict(self, rel_path: str) -> None:
        hook = self.spec.external_conflict
        if hook is None or self._conflict_applied:
            return
        if rel_path.replace("\\", "/") != hook.target_path.replace("\\", "/"):
            return
        self._read_counts[rel_path] = self._read_counts.get(rel_path, 0) + 1
        if self._read_counts[rel_path] >= hook.trigger_on_read_count:
            target = self.workspace_dir / hook.target_path
            target.write_bytes(hook.new_content.replace("\r\n", "\n").encode("utf-8"))
            self._conflict_applied = True

    def collect_final_snapshot(self) -> dict[str, Any]:
        """Collect post-run git status & commit summary for trace metadata."""
        snapshot: dict[str, Any] = {"workspace_dir": str(self.workspace_dir)}
        if self.spec.init_git and (self.workspace_dir / ".git").exists():
            st = subprocess.run(
                ["git", "status", "--short"],
                cwd=str(self.workspace_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            lg = subprocess.run(
                ["git", "log", "-n", "5", "--oneline"],
                cwd=str(self.workspace_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            snapshot["git_status"] = st.stdout.strip()
            snapshot["git_log"] = lg.stdout.strip()
        return snapshot

    def teardown(self, *, keep_workspace: bool = False) -> None:
        if self.toolkit is not None:
            self.toolkit.cleanup_background_procs()
        if not keep_workspace and self.workspace_dir.exists():
            shutil.rmtree(self.workspace_dir, ignore_errors=True)
