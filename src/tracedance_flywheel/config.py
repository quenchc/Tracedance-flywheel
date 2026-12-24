"""Configuration loader for TraceDance Flywheel."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field


class DefaultsConfig(BaseModel):
    base_url_env: str = "DEEPSEEK_BASE_URL"
    default_base_url: str = "https://api.deepseek.com"
    api_key_env: str = "DEEPSEEK_API_KEY"
    timeout_seconds: float = 120.0
    max_retries: int = 4
    backoff_base_seconds: float = 1.5
    max_concurrency: int = 4


class ModelPricing(BaseModel):
    input: float = 0.0
    input_cache_hit: float = 0.0
    output: float = 0.0


class RoleModelConfig(BaseModel):
    model: str
    temperature: Optional[float] = None
    max_tokens: int = 4096
    base_url: Optional[str] = None
    api_key_env: Optional[str] = None


class JudgeConfig(RoleModelConfig):
    name: str


class RolesConfig(BaseModel):
    source_agent: RoleModelConfig
    source_agent_reasoner: RoleModelConfig
    strong_model: RoleModelConfig
    fast_model: RoleModelConfig
    reviewer_model: RoleModelConfig
    judge_panel: list[JudgeConfig] = Field(default_factory=list)


class AppConfig(BaseModel):
    project_root: Path
    defaults: DefaultsConfig = Field(default_factory=DefaultsConfig)
    pricing_per_million_usd: dict[str, ModelPricing] = Field(default_factory=dict)
    roles: RolesConfig

    def get_role(self, role_name: str) -> RoleModelConfig:
        """Retrieve model configuration for a named role."""
        if not hasattr(self.roles, role_name):
            raise KeyError(f"Unknown model role: {role_name!r}")
        value = getattr(self.roles, role_name)
        if not isinstance(value, RoleModelConfig):
            raise TypeError(f"Role {role_name!r} is not a single RoleModelConfig")
        return value

    def resolve_base_url(self, role_cfg: Optional[RoleModelConfig] = None) -> str:
        """Resolve the API base URL for a role."""
        if role_cfg and role_cfg.base_url:
            return role_cfg.base_url.rstrip("/")
        env_val = os.getenv(self.defaults.base_url_env)
        if env_val and env_val.strip():
            return env_val.strip().rstrip("/")
        return self.defaults.default_base_url.rstrip("/")

    def resolve_api_key(
        self, role_cfg: Optional[RoleModelConfig] = None, *, required: bool = True
    ) -> Optional[str]:
        """Resolve API key from environment (after loading .env)."""
        env_name = (
            role_cfg.api_key_env
            if role_cfg and role_cfg.api_key_env
            else self.defaults.api_key_env
        )
        api_key = os.getenv(env_name)
        if api_key and api_key.strip() and api_key.strip() != "your_deepseek_api_key_here":
            return api_key.strip()
        if required:
            raise RuntimeError(
                f"Missing API key in environment variable {env_name!r}. "
                f"Please copy `.env.example` to `.env` in {self.project_root} and set {env_name}, "
                f"or export it in your shell."
            )
        return None

    def get_pricing(self, model: str) -> ModelPricing:
        """Return configured pricing for a model name (defaults to zero if unknown)."""
        return self.pricing_per_million_usd.get(model, ModelPricing())

    @property
    def tasks_dir(self) -> Path:
        return self.project_root / "configs" / "tasks"

    @property
    def agents_dir(self) -> Path:
        return self.project_root / "configs" / "agents"

    @property
    def data_dir(self) -> Path:
        return self.project_root / "data"

    @property
    def traces_dir(self) -> Path:
        return self.data_dir / "traces"

    @property
    def mining_runs_dir(self) -> Path:
        return self.data_dir / "mining_runs"

    @property
    def flywheel_dir(self) -> Path:
        return self.data_dir / "flywheel"

    @property
    def events_jsonl_path(self) -> Path:
        return self.flywheel_dir / "events.jsonl"

    @property
    def cycles_jsonl_path(self) -> Path:
        return self.flywheel_dir / "cycles.jsonl"

    @property
    def proposals_dir(self) -> Path:
        return self.flywheel_dir / "proposals"

    @property
    def gates_dir(self) -> Path:
        return self.flywheel_dir / "gates"

    @property
    def specs_dir(self) -> Path:
        return self.data_dir / "specs"

    @property
    def benchmarks_dir(self) -> Path:
        return self.data_dir / "benchmarks"

    @property
    def eval_runs_dir(self) -> Path:
        return self.data_dir / "eval_runs"

    @property
    def training_exports_dir(self) -> Path:
        return self.data_dir / "training_exports"


def find_project_root(start: Optional[Path] = None) -> Path:
    """Walk up from start (or cwd / package location) to locate project root."""
    candidates: list[Path] = []
    if start is not None:
        candidates.append(start.resolve())
    candidates.append(Path.cwd().resolve())
    candidates.append(Path(__file__).resolve().parent.parent.parent)

    for base in candidates:
        for parent in [base, *base.parents]:
            if (parent / "configs" / "models.yaml").is_file():
                return parent
    raise FileNotFoundError(
        "Could not locate project root containing configs/models.yaml"
    )


def load_config(
    project_root: Optional[Path] = None,
    models_yaml: Optional[Path] = None,
) -> AppConfig:
    """Load .env and configs/models.yaml into a validated AppConfig."""
    root = project_root.resolve() if project_root else find_project_root()
    env_file = root / ".env"
    if env_file.is_file():
        load_dotenv(env_file, override=False)

    cfg_path = models_yaml or (root / "configs" / "models.yaml")
    with cfg_path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}

    return AppConfig(
        project_root=root,
        defaults=DefaultsConfig.model_validate(raw.get("defaults", {})),
        pricing_per_million_usd={
            k: ModelPricing.model_validate(v)
            for k, v in (raw.get("pricing_per_million_usd") or {}).items()
        },
        roles=RolesConfig.model_validate(raw["roles"]),
    )
