"""DeepSeek / OpenAI-compatible async HTTP client with retries, concurrency, and cost accounting."""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx

from tracedance_flywheel.config import AppConfig, ModelPricing, RoleModelConfig
from tracedance_flywheel.schema import TokenUsage, ToolCall, ToolDefinition


@dataclass
class LLMResponse:
    """Parsed assistant response from a Chat Completions call."""

    model: str
    content: Optional[str]
    reasoning_content: Optional[str]
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: Optional[str] = None
    usage: TokenUsage = field(default_factory=TokenUsage)
    latency_ms: int = 0
    raw_response: dict[str, Any] = field(default_factory=dict)


def estimate_cost_usd(usage: TokenUsage, pricing: ModelPricing) -> float:
    """Compute estimated USD cost accounting for DeepSeek prompt cache hits."""
    cache_hits = min(usage.prompt_cache_hit_tokens, usage.prompt_tokens)
    cache_misses = max(0, usage.prompt_tokens - cache_hits)
    cost = (
        (cache_misses / 1_000_000.0) * pricing.input
        + (cache_hits / 1_000_000.0) * pricing.input_cache_hit
        + (usage.completion_tokens / 1_000_000.0) * pricing.output
    )
    return round(cost, 8)


def parse_chat_completion_response(
    payload: dict[str, Any],
    *,
    requested_model: str,
    pricing: ModelPricing,
    latency_ms: int = 0,
) -> LLMResponse:
    """Parse an OpenAI/DeepSeek chat completion JSON payload into an LLMResponse.

    Explicitly separates `reasoning_content` from `content` and tolerates malformed
    tool-call JSON arguments by recording `parse_error` without crashing the trace.
    """
    choices = payload.get("choices") or []
    if not choices:
        raise ValueError(f"Empty choices in completion response: {payload}")

    choice = choices[0]
    message = choice.get("message") or {}
    content = message.get("content")
    reasoning_content = message.get("reasoning_content")
    finish_reason = choice.get("finish_reason")

    parsed_tool_calls: list[ToolCall] = []
    for idx, raw_tc in enumerate(message.get("tool_calls") or []):
        fn = raw_tc.get("function") or {}
        tc_id = str(raw_tc.get("id") or f"call_{idx}")
        tc_name = str(fn.get("name") or "")
        raw_args = fn.get("arguments")
        if raw_args is None:
            raw_args_str = "{}"
        elif isinstance(raw_args, str):
            raw_args_str = raw_args
        else:
            raw_args_str = json.dumps(raw_args, ensure_ascii=False)

        parsed_args: dict[str, Any] = {}
        parse_error: Optional[str] = None
        if raw_args_str.strip():
            try:
                loaded = json.loads(raw_args_str)
                if isinstance(loaded, dict):
                    parsed_args = loaded
                else:
                    parse_error = f"Expected JSON object for tool arguments, got {type(loaded).__name__}"
            except json.JSONDecodeError as exc:
                parse_error = f"Invalid JSON arguments: {exc}"

        parsed_tool_calls.append(
            ToolCall(
                id=tc_id,
                name=tc_name,
                arguments=parsed_args,
                raw_arguments=raw_args_str,
                parse_error=parse_error,
            )
        )

    raw_usage = payload.get("usage") or {}
    prompt_tokens = int(raw_usage.get("prompt_tokens") or 0)
    completion_tokens = int(raw_usage.get("completion_tokens") or 0)
    total_tokens = int(raw_usage.get("total_tokens") or (prompt_tokens + completion_tokens))
    prompt_cache_hit_tokens = int(
        raw_usage.get("prompt_cache_hit_tokens")
        or (raw_usage.get("prompt_tokens_details") or {}).get("cached_tokens")
        or 0
    )
    reasoning_tokens = int(
        (raw_usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0
    )
    usage = TokenUsage(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        prompt_cache_hit_tokens=prompt_cache_hit_tokens,
        reasoning_tokens=reasoning_tokens,
    )
    usage.estimated_cost_usd = estimate_cost_usd(usage, pricing)

    return LLMResponse(
        model=str(payload.get("model") or requested_model),
        content=content,
        reasoning_content=reasoning_content,
        tool_calls=parsed_tool_calls,
        finish_reason=finish_reason,
        usage=usage,
        latency_ms=latency_ms,
        raw_response=payload,
    )


def _is_reasoning_model(model_name: str) -> bool:
    lowered = model_name.lower()
    return "reasoner" in lowered or lowered.startswith("o1") or lowered.startswith("o3")


class DeepSeekClient:
    """Async OpenAI-compatible client tailored for DeepSeek chat & reasoner models."""

    def __init__(
        self,
        config: AppConfig,
        *,
        max_concurrency: Optional[int] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
    ) -> None:
        self.config = config
        concurrency = max_concurrency or config.defaults.max_concurrency
        self._semaphore = asyncio.Semaphore(max(1, concurrency))
        self._transport = transport
        self._client: Optional[httpx.AsyncClient] = None
        self.total_usage = TokenUsage()
        self.call_count = 0

    async def __aenter__(self) -> DeepSeekClient:
        self._ensure_client()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(self.config.defaults.timeout_seconds),
                transport=self._transport,
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def chat_completion(
        self,
        *,
        messages: list[dict[str, Any]],
        role_cfg: Optional[RoleModelConfig] = None,
        model: Optional[str] = None,
        tools: Optional[list[ToolDefinition]] = None,
        tool_choice: Optional[str | dict[str, Any]] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None,
        response_format: Optional[dict[str, Any]] = None,
    ) -> LLMResponse:
        """Send a chat completion request with exponential backoff and cost tracking."""
        resolved_model = model or (role_cfg.model if role_cfg else "deepseek-chat")
        base_url = self.config.resolve_base_url(role_cfg)
        api_key = self.config.resolve_api_key(role_cfg, required=True)
        resolved_max_tokens = (
            max_tokens
            if max_tokens is not None
            else (role_cfg.max_tokens if role_cfg else 4096)
        )
        resolved_temp = (
            temperature
            if temperature is not None
            else (role_cfg.temperature if role_cfg else None)
        )

        body: dict[str, Any] = {
            "model": resolved_model,
            "messages": messages,
            "max_tokens": resolved_max_tokens,
        }
        if resolved_temp is not None and not _is_reasoning_model(resolved_model):
            body["temperature"] = resolved_temp
        if tools:
            body["tools"] = [t.model_dump() for t in tools]
            if tool_choice is not None:
                body["tool_choice"] = tool_choice
        if response_format is not None:
            body["response_format"] = response_format

        url = f"{base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        client = self._ensure_client()
        max_retries = self.config.defaults.max_retries
        backoff_base = self.config.defaults.backoff_base_seconds
        last_error: Optional[Exception] = None

        async with self._semaphore:
            for attempt in range(max_retries + 1):
                t0 = time.perf_counter()
                try:
                    resp = await client.post(url, headers=headers, json=body)
                    latency_ms = int((time.perf_counter() - t0) * 1000)

                    if resp.status_code == 200:
                        payload = resp.json()
                        parsed = parse_chat_completion_response(
                            payload,
                            requested_model=resolved_model,
                            pricing=self.config.get_pricing(resolved_model),
                            latency_ms=latency_ms,
                        )
                        self.total_usage = self.total_usage.add(parsed.usage)
                        self.call_count += 1
                        return parsed

                    retryable = resp.status_code in {408, 409, 429, 500, 502, 503, 504}
                    err_text = resp.text[:500]
                    last_error = RuntimeError(
                        f"DeepSeek API HTTP {resp.status_code}: {err_text}"
                    )
                    if not retryable or attempt >= max_retries:
                        raise last_error

                    retry_after = resp.headers.get("Retry-After")
                    if retry_after and retry_after.isdigit():
                        delay = float(retry_after)
                    else:
                        delay = backoff_base * (2**attempt)
                    await asyncio.sleep(min(delay, 30.0))

                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    last_error = exc
                    if attempt >= max_retries:
                        raise RuntimeError(
                            f"DeepSeek API transport error after {max_retries + 1} attempts: {exc}"
                        ) from exc
                    await asyncio.sleep(min(backoff_base * (2**attempt), 30.0))

        raise RuntimeError(f"DeepSeek API call failed: {last_error}")
