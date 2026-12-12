"""Safe synchronous legacy CRM E8 calls for Manager J1 through the local CRM MCP raw-capability route.

The Manager process owns the optional endpoint and bearer in its own runtime
environment.  This module never reads CRM configuration files, never follows
redirects, and exposes only the three read-only legacy CRM E8 capabilities Manager needs.
"""

from __future__ import annotations

import asyncio
import math
import re
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from time import monotonic
from typing import Any, cast

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from .config import CrmMcpConnectionConfig, get_crm_mcp_connection_config
from .mcp_results import payload_from_tool_result as _payload_from_tool_result
from .web_research_gateway import (
    FETCH_PAGE_EXCERPT_CAPABILITY,
    RESEARCH_PART_PUBLIC_EVIDENCE_CAPABILITY,
    SEARCH_WEB_MULTI_CAPABILITY,
    CapabilityWebResearchGatewayAdapter,
    WebResearchGateway,
    _compact_execution,
)


CRM_MCP_E8_TIMEOUT_SECONDS = 8.0
_MAX_TIMEOUT_SECONDS = 10.0
_SYNC_GRACE_SECONDS = 1.0
_SCHEMA_TTL_SECONDS = 60.0
_SCHEMA_HASH = re.compile(r"[0-9a-f]{16}")
_SCHEMA_MISMATCH = "schema_hash_mismatch_rediscover_capability"
_SUPPORTED_CAPABILITIES = frozenset(
    {
        RESEARCH_PART_PUBLIC_EVIDENCE_CAPABILITY,
        SEARCH_WEB_MULTI_CAPABILITY,
        FETCH_PAGE_EXCERPT_CAPABILITY,
    }
)
_GENERIC_WEB_TIMEOUT_SECONDS = {
    SEARCH_WEB_MULTI_CAPABILITY: 30.0,
    FETCH_PAGE_EXCERPT_CAPABILITY: 20.0,
}


@dataclass(frozen=True)
class _CachedSchema:
    schema_hash: str
    expires_at: float


def _bounded_timeout(value: Any) -> float:
    if isinstance(value, bool):
        return CRM_MCP_E8_TIMEOUT_SECONDS
    try:
        timeout = float(value)
    except (TypeError, ValueError, OverflowError):
        return CRM_MCP_E8_TIMEOUT_SECONDS
    if not math.isfinite(timeout) or timeout <= 0:
        return CRM_MCP_E8_TIMEOUT_SECONDS
    return min(timeout, _MAX_TIMEOUT_SECONDS)


def _failure(code: str, *, retryable: bool) -> dict[str, Any]:
    return {"ok": False, "error": {"code": code, "retryable": retryable}}


def _capability_failure(payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """Preserve bounded upstream diagnostics without exception text or headers."""
    body = dict(payload or {})
    for _ in range(3):
        nested = body.get("data")
        if body.get("ok") is False or not isinstance(nested, Mapping):
            break
        body = dict(nested)
    error = body.get("error")
    code = error.get("code") if isinstance(error, Mapping) else None
    valid = isinstance(code, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,79}", code)
    result = _failure(
        cast(str, code) if valid else "crm_mcp_capability_failed",
        retryable=bool(error.get("retryable", True)) if isinstance(error, Mapping) else True,
    )
    result["cause_unknown"] = (
        bool(body.get("cause_unknown"))
        or not valid
        or code in {"capability_failed", "crm_mcp_capability_failed", "cause_unknown"}
    )
    for name in ("status_code", "requested_chars", "effective_chars"):
        value = body.get(name)
        if type(value) is int and 0 <= value <= (599 if name == "status_code" else 100000):
            result[name] = value
    mime = body.get("content_type")
    if isinstance(mime, str) and re.fullmatch(r"[a-z0-9.+-]+/[a-z0-9.+-]+", mime):
        result["content_type"] = mime
    if execution := _compact_execution(body.get("execution")):
        result["execution"] = execution
    return result


def _schema_hash_for_capability(payload: Mapping[str, Any], capability: str) -> str | None:
    summary = payload.get("summary")
    data = payload.get("data")
    if payload.get("ok") is not True or not isinstance(summary, Mapping) or not isinstance(data, Mapping):
        return None
    schema_hash = str(summary.get("schema_hash") or "")
    input_schema = data.get("input_schema")
    if (
        summary.get("name") != capability
        or summary.get("risk") != "read"
        or not _SCHEMA_HASH.fullmatch(schema_hash)
        or not isinstance(input_schema, Mapping)
    ):
        return None
    return schema_hash


def _schema_mismatch(payload: dict[str, Any] | None, capability: str, sent_hash: str) -> bool:
    if payload is None or payload.get("ok") is not False or payload.get("status") != "blocked":
        return False
    summary = payload.get("summary")
    warnings = payload.get("warnings")
    if not isinstance(summary, Mapping) or not isinstance(warnings, list):
        return False
    current_hash = summary.get("current_schema_hash")
    return (
        summary.get("name") == capability
        and isinstance(current_hash, str)
        and _SCHEMA_HASH.fullmatch(current_hash) is not None
        and current_hash != sent_hash
        and _SCHEMA_MISMATCH in warnings
    )


def _bound_raw_read_failure(
    payload: Mapping[str, Any] | None, capability: str, sent_hash: str
) -> Mapping[str, Any] | None:
    """Identify the executor error inside a failed CRM raw read envelope."""
    if (
        payload is None
        or payload.get("format") != "agent_envelope_v2"
        or payload.get("ok") is not False
        or payload.get("status") != "failed"
        or "run_id" not in payload
        or payload["run_id"] is not None
    ):
        return None
    summary = payload.get("summary")
    data = payload.get("data")
    if (
        isinstance(summary, Mapping)
        and summary.get("name") == capability
        and summary.get("risk") == "read"
        and summary.get("schema_hash") == sent_hash
        and isinstance(data, Mapping)
        and data.get("ok") is False
    ):
        return data
    return None


def _run_sync(factory: Callable[[], Any], *, timeout_seconds: float) -> Any:
    """Run a coroutine factory without nesting an event loop in a sync MCP tool."""

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(factory())

    state: dict[str, Any] = {}
    completed = threading.Event()

    def run() -> None:
        try:
            state["result"] = asyncio.run(factory())
        except Exception as exc:  # noqa: BLE001 - re-raised to the sanitized public boundary below
            state["error"] = exc
        finally:
            completed.set()

    worker = threading.Thread(target=run, name="autostop-e8-crm-mcp", daemon=True)
    worker.start()
    if not completed.wait(timeout_seconds + _SYNC_GRACE_SECONDS):
        raise TimeoutError("crm_mcp_sync_timeout")
    if "error" in state:
        raise state["error"]
    return state.get("result")


class LoopbackCrmMcpWebResearchTransport:
    """A narrow synchronous transport for discovered read-only legacy CRM E8 raw capabilities."""

    def __init__(
        self,
        config: CrmMcpConnectionConfig,
        *,
        timeout_seconds: float = CRM_MCP_E8_TIMEOUT_SECONDS,
    ) -> None:
        self._config = config
        self._timeout_seconds = _bounded_timeout(timeout_seconds)
        self._schemas: dict[str, _CachedSchema] = {}
        self._schema_lock = threading.Lock()

    def __call__(self, capability: str, arguments: dict[str, Any]) -> dict[str, Any]:
        return self.invoke(capability, arguments)

    def invoke(self, capability: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if self._config.error_code:
            return _failure(self._config.error_code, retryable=False)
        if capability not in _SUPPORTED_CAPABILITIES or not isinstance(arguments, dict):
            return _failure("crm_mcp_capability_not_allowed", retryable=False)
        timeout_seconds = max(self._timeout_seconds, _GENERIC_WEB_TIMEOUT_SECONDS.get(capability, 0.0))
        try:
            return _run_sync(
                lambda: self._invoke_async(capability, dict(arguments), timeout_seconds),
                timeout_seconds=timeout_seconds,
            )
        except Exception:  # noqa: BLE001 - do not expose URL, bearer, or upstream exceptions.
            return _failure("crm_mcp_transport_failed", retryable=True)

    async def _invoke_async(self, capability: str, arguments: dict[str, Any], timeout_seconds: float) -> dict[str, Any]:
        return await asyncio.wait_for(
            self._invoke_session(capability, arguments, timeout_seconds),
            timeout=timeout_seconds,
        )

    async def _invoke_session(
        self, capability: str, arguments: dict[str, Any], timeout_seconds: float
    ) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {self._config.bearer_token}"}
        async with httpx.AsyncClient(
            timeout=timeout_seconds,
            follow_redirects=False,
            headers=headers,
            trust_env=False,
        ) as http_client:
            async with streamable_http_client(self._config.url, http_client=http_client) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    return await self._invoke_capability(
                        session, capability, arguments, timedelta(seconds=timeout_seconds)
                    )

    async def _discover_schema(
        self, session: ClientSession, capability: str, timeout: timedelta, previous: _CachedSchema | None
    ) -> _CachedSchema | None:
        result = await session.call_tool(
            "get_raw_capability_schema", {"name": capability}, read_timeout_seconds=timeout
        )
        payload = _payload_from_tool_result(result)
        if result.isError or payload is None:
            return None
        schema_hash = _schema_hash_for_capability(payload, capability)
        if schema_hash is None:
            return None
        schema = _CachedSchema(schema_hash, monotonic() + _SCHEMA_TTL_SECONDS)
        with self._schema_lock:
            if self._schemas.get(capability) is previous:
                self._schemas[capability] = schema
        return schema

    async def _invoke_capability(
        self, session: ClientSession, capability: str, arguments: dict[str, Any], timeout: timedelta
    ) -> dict[str, Any]:
        for allow_refresh in (True, False):
            with self._schema_lock:
                schema = self._schemas.get(capability)
            if schema is None or monotonic() >= schema.expires_at:
                schema = await self._discover_schema(session, capability, timeout, schema)
                if schema is None:
                    return _failure("crm_mcp_schema_discovery_failed", retryable=True)

            sent_hash = schema.schema_hash
            result = await session.call_tool(
                "call_raw_capability",
                {
                    "name": capability,
                    "arguments": arguments,
                    "schema_hash": sent_hash,
                    # Generic raw compaction would truncate the bounded excerpt.
                    "allow_large_output": capability == FETCH_PAGE_EXCERPT_CAPABILITY,
                },
                read_timeout_seconds=timeout,
            )
            payload = _payload_from_tool_result(result)
            if not _schema_mismatch(payload, capability, sent_hash):
                break
            with self._schema_lock:
                if self._schemas.get(capability) is schema:
                    self._schemas[capability] = _CachedSchema(schema.schema_hash, float("-inf"))
            if not allow_refresh:
                return _failure(_SCHEMA_MISMATCH, retryable=False)

        if result.isError or payload is None:
            raw_failure = _bound_raw_read_failure(payload, capability, sent_hash)
            return _capability_failure(raw_failure or payload)
        data = payload.get("data")
        if payload.get("ok") is not True or not isinstance(data, Mapping):
            return _capability_failure(payload)
        raw_data = dict(data)
        # Gateway v2 may wrap the capability result in another gateway envelope.
        for _ in range(3):
            if raw_data.get("ok") is False:
                return _capability_failure(raw_data)
            nested = raw_data.get("data")
            if raw_data.get("ok") is not True or not isinstance(nested, Mapping):
                break
            raw_data = dict(nested)
        return {"ok": True, "data": raw_data}


def build_crm_mcp_web_research_gateway(
    config: CrmMcpConnectionConfig | None = None,
) -> WebResearchGateway | None:
    """Return an installed-capable legacy CRM E8 gateway, or ``None`` for explicit fallback.

    A partial or invalid configuration remains a configured route and therefore
    returns a structured failure rather than silently resuming local search.
    """

    connection = config if config is not None else get_crm_mcp_connection_config()
    if not connection.configured:
        return None
    return CapabilityWebResearchGatewayAdapter(LoopbackCrmMcpWebResearchTransport(connection))


__all__ = [
    "CRM_MCP_E8_TIMEOUT_SECONDS",
    "LoopbackCrmMcpWebResearchTransport",
    "build_crm_mcp_web_research_gateway",
]
