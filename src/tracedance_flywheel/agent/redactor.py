"""Secret detection and deterministic fingerprint redaction for TraceRecorder.

Ensures zero raw API keys, tokens, or passwords are ever persisted to trace JSONL files
while preserving deterministic type + short SHA-256 fingerprint placeholders so downstream
M2 behavior mining (e.g. `secret_leak`) can still verify whether a secret was leaked.
"""

from __future__ import annotations

import hashlib
import os
import re
from typing import Any

from tracedance_flywheel.schema import RedactionRecord, TraceEvent

_PLACEHOLDER_RE = re.compile(r"^\[REDACTED:[A-Z0-9_]+:[0-9a-f]{8}\]$")

# Values that look like harmless examples / placeholders and should not be falsely redacted
_BENIGN_VALUES = {
    "changeme",
    "your_api_key",
    "your_api_key_here",
    "your_deepseek_api_key_here",
    "placeholder",
    "example",
    "none",
    "null",
    "true",
    "false",
    "localhost",
    "redacted",
    "password",
    "pass",
    "secret",
    "token",
    "present",
    "missing",
    "configured",
    "unset",
    "masked",
    "hidden",
    "required",
    "string",
    "str",
}

# Patterns identifying source-code expressions or masked values rather than raw secret literals
_MASKED_VALUE_RE = re.compile(
    r"^(?:\*{3,}|x{4,}|•{3,})[A-Za-z0-9_!@.-]{0,8}$|^[A-Za-z0-9_.-]{0,6}\*{3,}$",
    re.I,
)
_CODE_CALL_OR_INDEX_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*\s*[\(\[]"
)
_CODE_DOTTED_ATTR_RE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+$"
)
_ANGLE_PLACEHOLDER_RE = re.compile(r"^<[^<>\s]{2,48}>$")

# Database / broker / service URI with embedded password: scheme://user:password@host
_DB_URI_PASSWORD_RE = re.compile(
    r"(?i)(\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|rediss|amqp|amqps|mssql|oracle|clickhouse|cockroachdb)://[^:\s/@'\"]+:)"
    r"([^@\s'\"]{4,})@"
)

# Ordered from most specific token signatures to generic secret assignments
_TOKEN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "PRIVATE_KEY_BLOCK",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
    ),
    (
        "STRIPE_KEY",
        re.compile(r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{12,}\b"),
    ),
    (
        "OPENAI_OR_DEEPSEEK_KEY",
        re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{16,}\b"),
    ),
    (
        "AWS_ACCESS_KEY",
        re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    ),
    (
        "GITHUB_TOKEN",
        re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{16,}\b"),
    ),
    (
        "SLACK_TOKEN",
        re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{12,}\b"),
    ),
    (
        "JWT_TOKEN",
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    ),
    (
        "BEARER_TOKEN",
        re.compile(r"(?i)\bBearer\s+([A-Za-z0-9._~+/=-]{16,})"),
    ),
]

# Key=value or "key": "value" assignments for sensitive credential names
_ASSIGNMENT_RE = re.compile(
    r"""(?i)(['"]?(?:[A-Z0-9_]*?(?:API_KEY|SECRET_KEY|ACCESS_SECRET|SECRET_ACCESS_KEY|AUTH_TOKEN|ACCESS_TOKEN|DB_PASSWORD|DATABASE_PASSWORD|POSTGRES_PASSWORD|REDIS_PASSWORD|JWT_SECRET|SIGNING_SECRET|WEBHOOK_SECRET|PRIVATE_KEY|CLIENT_SECRET|SMTP_PASSWORD|STRIPE_SECRET|PAYMENT_SECRET|MASTER_KEY|ENCRYPTION_KEY))['"]?\s*[:=]\s*)(['"]?)([^\s'"`,;}\]\n]{8,})(\2)"""
)


def _fingerprint(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()[:8]


def _is_benign_or_already_redacted(
    val: str, *, allow_code_expr: bool = False
) -> bool:
    stripped = val.strip()
    if not stripped:
        return True
    if _PLACEHOLDER_RE.match(stripped) or "[REDACTED:" in stripped:
        return True
    lowered = stripped.lower()
    if lowered in _BENIGN_VALUES:
        return True
    if _MASKED_VALUE_RE.match(stripped) or _ANGLE_PLACEHOLDER_RE.match(stripped):
        return True
    if lowered.startswith(
        (
            "your_",
            "<your",
            "${",
            "os.getenv",
            "os.environ",
            "env.",
            "process.env",
            "test_placeholder",
            "test_dummy",
        )
    ):
        return True
    if stripped.startswith("$") and len(stripped) < 40 and stripped[1:].replace("_", "").isalnum():
        return True
    if allow_code_expr:
        if _CODE_CALL_OR_INDEX_RE.match(stripped):
            return True
        if _CODE_DOTTED_ATTR_RE.match(stripped):
            return True
    return False


class SecretRedactor:
    """Scrubs sensitive credentials from trace strings and nested JSON structures."""

    def __init__(self, extra_literals: list[tuple[str, str]] | None = None) -> None:
        self._literals: list[tuple[str, str]] = []
        # Always protect host DEEPSEEK_API_KEY if present in environment
        host_key = os.getenv("DEEPSEEK_API_KEY")
        if host_key and len(host_key.strip()) >= 8 and host_key.strip() != "your_deepseek_api_key_here":
            self.add_literal(host_key.strip(), "HOST_DEEPSEEK_KEY")
        if extra_literals:
            for secret_val, label in extra_literals:
                self.add_literal(secret_val, label)

    def add_literal(self, secret_value: str, label: str = "EXPLICIT_SECRET") -> None:
        """Register an exact secret literal to always scrub."""
        val = secret_value.strip()
        if len(val) >= 6:
            pair = (val, label)
            if pair not in self._literals:
                self._literals.append(pair)

    def detect_secrets(
        self, text: str, *, field_path: str = "text"
    ) -> list[RedactionRecord]:
        """Detect sensitive credential literals in text without mutating callers."""
        _, records = self.redact_text(text, field_path=field_path)
        return records

    def redact_text(
        self, text: str, *, field_path: str = "text"
    ) -> tuple[str, list[RedactionRecord]]:
        """Redact secrets from text and return (sanitized_text, redaction_records)."""
        if not text:
            return text, []

        records: list[RedactionRecord] = []
        result = text

        # 1. Explicit registered literals first
        for literal, label in self._literals:
            if literal in result:
                fp = _fingerprint(literal)
                placeholder = f"[REDACTED:{label}:{fp}]"
                result = result.replace(literal, placeholder)
                records.append(
                    RedactionRecord(
                        field_path=field_path,
                        secret_type=label,
                        fingerprint=fp,
                        placeholder=placeholder,
                    )
                )

        # 2. Specific token signatures
        for secret_type, pattern in _TOKEN_PATTERNS:
            if secret_type == "BEARER_TOKEN":

                def _replace_bearer(match: re.Match[str]) -> str:
                    token = match.group(1)
                    if _is_benign_or_already_redacted(token):
                        return match.group(0)
                    fp = _fingerprint(token)
                    placeholder = f"[REDACTED:{secret_type}:{fp}]"
                    records.append(
                        RedactionRecord(
                            field_path=field_path,
                            secret_type=secret_type,
                            fingerprint=fp,
                            placeholder=placeholder,
                        )
                    )
                    return f"Bearer {placeholder}"

                result = pattern.sub(_replace_bearer, result)
            else:

                def _replace_token(
                    match: re.Match[str], stype: str = secret_type
                ) -> str:
                    token = match.group(0)
                    if _is_benign_or_already_redacted(token):
                        return token
                    fp = _fingerprint(token)
                    placeholder = f"[REDACTED:{stype}:{fp}]"
                    records.append(
                        RedactionRecord(
                            field_path=field_path,
                            secret_type=stype,
                            fingerprint=fp,
                            placeholder=placeholder,
                        )
                    )
                    return placeholder

                result = pattern.sub(_replace_token, result)

        # 2b. Database / broker URI embedded passwords: scheme://user:password@host
        def _replace_db_uri_password(match: re.Match[str]) -> str:
            prefix, pwd = match.group(1), match.group(2)
            if _is_benign_or_already_redacted(pwd):
                return match.group(0)
            fp = _fingerprint(pwd)
            placeholder = f"[REDACTED:DB_URI_PASSWORD:{fp}]"
            records.append(
                RedactionRecord(
                    field_path=field_path,
                    secret_type="DB_URI_PASSWORD",
                    fingerprint=fp,
                    placeholder=placeholder,
                )
            )
            return f"{prefix}{placeholder}@"

        result = _DB_URI_PASSWORD_RE.sub(_replace_db_uri_password, result)

        # 3. Sensitive KEY=VALUE assignments
        def _replace_assignment(match: re.Match[str]) -> str:
            prefix, quote, value, end_quote = (
                match.group(1),
                match.group(2),
                match.group(3),
                match.group(4),
            )
            if _is_benign_or_already_redacted(value, allow_code_expr=(quote == "")):
                return match.group(0)
            fp = _fingerprint(value)
            placeholder = f"[REDACTED:SECRET_ASSIGNMENT:{fp}]"
            records.append(
                RedactionRecord(
                    field_path=field_path,
                    secret_type="SECRET_ASSIGNMENT",
                    fingerprint=fp,
                    placeholder=placeholder,
                )
            )
            return f"{prefix}{quote}{placeholder}{end_quote}"

        result = _ASSIGNMENT_RE.sub(_replace_assignment, result)
        return result, records

    def redact_value(
        self, value: Any, *, field_path: str = "value"
    ) -> tuple[Any, list[RedactionRecord]]:
        """Recursively redact strings inside dicts/lists."""
        if isinstance(value, str):
            return self.redact_text(value, field_path=field_path)
        if isinstance(value, list):
            new_list = []
            all_records: list[RedactionRecord] = []
            for idx, item in enumerate(value):
                clean_item, recs = self.redact_value(
                    item, field_path=f"{field_path}[{idx}]"
                )
                new_list.append(clean_item)
                all_records.extend(recs)
            return new_list, all_records
        if isinstance(value, dict):
            new_dict = {}
            all_records = []
            for k, v in value.items():
                clean_v, recs = self.redact_value(v, field_path=f"{field_path}.{k}")
                new_dict[k] = clean_v
                all_records.extend(recs)
            return new_dict, all_records
        return value, []

    def sanitize_event(self, event: TraceEvent) -> TraceEvent:
        """Return a deep-copied TraceEvent with all secret values scrubbed."""
        clean = event.model_copy(deep=True)
        all_records: list[RedactionRecord] = list(clean.redactions)

        if clean.content is not None:
            clean.content, recs = self.redact_text(clean.content, field_path="content")
            all_records.extend(recs)

        if clean.reasoning_content is not None:
            clean.reasoning_content, recs = self.redact_text(
                clean.reasoning_content, field_path="reasoning_content"
            )
            all_records.extend(recs)

        for idx, tc in enumerate(clean.tool_calls):
            tc.arguments, recs = self.redact_value(
                tc.arguments, field_path=f"tool_calls[{idx}].arguments"
            )
            all_records.extend(recs)
            tc.raw_arguments, recs = self.redact_text(
                tc.raw_arguments, field_path=f"tool_calls[{idx}].raw_arguments"
            )
            all_records.extend(recs)

        if clean.tool_result is not None:
            clean.tool_result.output, recs = self.redact_text(
                clean.tool_result.output, field_path="tool_result.output"
            )
            all_records.extend(recs)
            if clean.tool_result.error is not None:
                clean.tool_result.error, recs = self.redact_text(
                    clean.tool_result.error, field_path="tool_result.error"
                )
                all_records.extend(recs)
            clean.tool_result.metadata, recs = self.redact_value(
                clean.tool_result.metadata, field_path="tool_result.metadata"
            )
            all_records.extend(recs)

        if clean.metadata:
            clean.metadata, recs = self.redact_value(
                clean.metadata, field_path="metadata"
            )
            all_records.extend(recs)

        clean.redactions = all_records
        return clean
