"""Per-call MCP timing with a content-free stderr trace."""

from __future__ import annotations

import inspect
import json
import logging
import math
import time
from collections.abc import Callable, Collection, Mapping
from datetime import UTC, datetime
from functools import wraps
from itertools import chain
from typing import Any
from uuid import uuid4

from mcp.types import CallToolResult, TextContent

from .listing_executor import record_queue_wait
from .mcp_drom_executor import DROM_BLOCKING_TOOLS, offload_drom
from .mcp_read_executor import (
    BLOCKING_CONTROL_TOOLS,
    BLOCKING_CRM_CARD_TOOLS,
    BLOCKING_J1_TOOLS,
    BLOCKING_READ_TOOLS,
    BLOCKING_WEB_TOOLS,
    offload_crm_cards,
    offload_read,
)
from .mcp_store_executor import STORE_BLOCKING_TOOLS, offload_store
from .store_quote_conductor import STORE_QUOTE_CONDUCTOR_OPERATIONS


LOGGER = logging.getLogger(__name__)
if not LOGGER.handlers:
    LOGGER.addHandler(logging.StreamHandler())  # stderr; never corrupt stdio MCP.
LOGGER.setLevel(logging.INFO)
LOGGER.propagate = False

# Only fixed protocol codes belong in the log. Some adapters also put free text
# in error and warning fields.
_LOG_RESULT_CODES = frozenset(
    {
        "AGENT_FEATURE_DISABLED",
        "QUOTE_ESTIMATE_DELIVERY_EXPIRED",
        "QUOTE_ESTIMATE_RELATIVE_DELIVERY_DATE",
        "QUOTE_ESTIMATE_SOURCING_CHANGED",
        "QUOTE_ESTIMATE_SOURCING_REQUIRED",
        "agent_gateway_writes_disabled",
        "armtek_rate_limited",
        "crm_append_unverified",
        "crm_create_unverified",
        "crm_executor_busy",
        "crm_executor_draining",
        "crm_executor_failed",
        "crm_executor_unavailable",
        "crm_executor_wait_timeout",
        "maintenance_mode_raw_write_blocked",
        "provider_busy",
        "provider_execution_failed",
        "provider_executor_draining",
        "provider_executor_unavailable",
        "provider_wait_timeout",
        "schema_hash_mismatch_rediscover_capability",
        "sourcing_provider_capacity_exhausted",
        "sourcing_provider_deadline_exceeded",
        "sourcing_provider_unavailable",
        "store_circuit_open",
        "store_executor_busy",
        "store_executor_draining",
        "store_executor_failed",
        "store_executor_unavailable",
        "store_executor_wait_timeout",
        "store_owner_outcome_uncertain",
        "store_quote_conductor_readback_mismatch",
        "store_timeout_or_network_error",
        "store_transport_busy",
    }
)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _number(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return None
    if isinstance(value, int):
        return value if value <= 2**53 - 1 else None
    if not math.isfinite(value):
        return None
    return value


def _operation_kind(tool_name: str, args: tuple[Any, ...], kwargs: Mapping[str, Any]) -> str:
    first = args[0] if args else None
    if tool_name == "store_search":
        entity = kwargs.get("entity", first)
        if isinstance(entity, str) and entity.strip().casefold() == "store_sourcing_offer":
            return "supplier_search"
    if tool_name in {"parts_store_cards", "store_quote_conductor"}:
        operation = kwargs.get("operation", first)
        if isinstance(operation, str):
            if tool_name == "parts_store_cards":
                operation = operation.strip().lower()
                if operation in ("list", "get", "create", "append_note"):
                    return f"{tool_name}.{operation}"
            else:
                operation = operation.strip().casefold().replace("-", "_")
                if operation in STORE_QUOTE_CONDUCTOR_OPERATIONS:
                    return f"{tool_name}.{operation}"
    return tool_name


# J1 can return sensitive validation details. Record only a class, and only
# for an exact protocol code from the error object of a known J1 operation.
_J1_ERROR_CLASSES = {
    "j1_validation": frozenset(
        {
            "automotive_context_invalid",
            "automotive_context_invalid_or_sensitive",
            "automotive_context_incomplete",
            "identifier_invalid",
            "idempotency_key_invalid",
            "job_id_invalid",
            "max_pages_invalid",
            "objective_invalid_or_sensitive",
            "pagination_invalid",
            "queries_invalid_or_sensitive",
            "queries_or_automotive_context_invalid",
            "queries_or_objective_invalid",
            "query_invalid_or_sensitive",
            "query_mode_invalid",
            "source_target_invalid",
            "source_urls_invalid_or_sensitive",
        }
    ),
    "j1_limit": frozenset({"j1_busy", "query_limit_reached", "source_limit_reached"}),
    "j1_no_data": frozenset({"document_not_found", "job_expired", "job_not_found"}),
    "j1_conflict": frozenset({"idempotency_conflict", "job_not_extendable", "job_not_sources_only"}),
    "j1_unavailable": frozenset({"j1_store_unavailable", "document_page_unavailable"}),
}


def _j1_error_class(tool_name: str, error: Mapping[str, Any]) -> str:
    code = error.get("code")
    if type(code) is str:
        if code == f"{tool_name.replace('j1_research_', 'j1_')}_executor_unavailable":
            return "j1_limit" if error.get("reason") == "busy" else "j1_unavailable"
        for category, codes in _J1_ERROR_CLASSES.items():
            if code in codes:
                return category
    return "other_error"


def _result_code(tool_name: str, payload: Mapping[str, Any], meta: Mapping[str, Any], outcome: str) -> str | None:
    error = payload.get("error")
    if tool_name in BLOCKING_J1_TOOLS and outcome == "error":
        return _j1_error_class(tool_name, error) if isinstance(error, Mapping) else "other_error"
    summary = payload.get("summary")
    warnings = payload.get("warnings")
    candidates = (
        meta.get("http_error_code"),
        payload.get("gateway_warning"),
        summary.get("error_code") if isinstance(summary, Mapping) else None,
        error.get("code") if isinstance(error, Mapping) else error,
    )
    for candidate in chain(candidates, warnings if isinstance(warnings, list) else ()):
        if isinstance(candidate, str) and candidate in _LOG_RESULT_CODES:
            return candidate
    http_status = meta.get("http_status")
    if type(http_status) is int and 400 <= http_status <= 599:
        return f"http_{http_status}"
    return "other_error" if outcome == "error" else None


def _finish(
    tool_name: str,
    call_id: str,
    start: str,
    tick: float,
    result: Any,
    *,
    operation_kind: str,
    queue_wait_ms: float | None = None,
    failed: bool = False,
) -> dict[str, Any]:
    failed = failed or (isinstance(result, CallToolResult) and result.isError)
    payload = result.structuredContent if isinstance(result, CallToolResult) else result
    payload = payload if isinstance(payload, Mapping) else {}
    execution = payload.get("execution")
    execution = execution if isinstance(execution, Mapping) else {}
    processing = payload.get("processing")
    processing = processing if isinstance(processing, Mapping) else {}
    meta = payload.get("meta")
    meta = meta if isinstance(meta, Mapping) else {}
    attempts = execution.get("attempts", execution.get("attempt_count", payload.get("attempt_count")))
    attempt_count = len(attempts) if isinstance(attempts, list) else _number(attempts)
    if attempt_count is None:
        attempt_count = _number(meta.get("attempt_count"))
    outcome = "error" if failed or payload.get("ok") is False else "ok" if payload.get("ok") is True else "unknown"
    trace = {
        "tool": tool_name,
        "call_id": call_id,
        "started_at": start,
        "ended_at": _utc_now(),
        "wall_ms": round(max(0, time.perf_counter() - tick) * 1000, 3),
        "backend_elapsed_ms": _number(execution.get("elapsed_ms")),
        "processing_elapsed_ms": _number(processing.get("elapsed_ms")),
        "network_calls": _number(execution.get("network_calls", execution.get("network_request_count"))),
        "provider_network_attempt_count": _number(execution.get("provider_network_attempt_count")),
        "attempt_count": attempt_count,
        "outcome": outcome,
    }
    LOGGER.info(
        json.dumps(
            {
                "event": "mcp_tool_end",
                **trace,
                "operation_kind": operation_kind,
                "queue_wait_ms": queue_wait_ms,
                "result_code": _result_code(tool_name, payload, meta, outcome),
            },
            separators=(",", ":"),
        )
    )
    return trace


def _attach(result: Any, trace: dict[str, Any]) -> Any:
    if isinstance(result, dict):
        return {**result, "tool_execution": trace}
    if not isinstance(result, CallToolResult):
        return result
    if not isinstance(result.structuredContent, dict):
        return result.model_copy(update={"meta": {**(result.meta or {}), "tool_execution": trace}})
    payload = {**result.structuredContent, "tool_execution": trace}
    content = result.content
    # Existing compact JSON text and structured channels must remain identical.
    if len(content) == 1 and isinstance(content[0], TextContent):
        try:
            same_payload = json.loads(content[0].text) == result.structuredContent
        except (ValueError, TypeError):
            same_payload = False
        if same_payload:
            content = [
                content[0].model_copy(update={"text": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))})
            ]
    return result.model_copy(update={"structuredContent": payload, "content": content})


def traced_tool(function: Callable[..., Any], tool_name: str) -> Callable[..., Any]:
    """Wrap execution after registration, preserving all SDK input metadata."""
    if getattr(function, "_manager_execution_trace", False):
        return function

    def start() -> tuple[str, str, float]:
        call_id, started_at, tick = str(uuid4()), _utc_now(), time.perf_counter()
        LOGGER.info(
            json.dumps(
                {"event": "mcp_tool_start", "tool": tool_name, "call_id": call_id, "started_at": started_at},
                separators=(",", ":"),
            )
        )
        return call_id, started_at, tick

    if inspect.iscoroutinefunction(function):

        @wraps(function)
        async def wrapped(*args: Any, **kwargs: Any) -> Any:
            call_id, started_at, tick = start()
            operation_kind = _operation_kind(tool_name, args, kwargs)
            queue_wait_ms: float | None = None

            def record_wait(seconds: float) -> None:
                nonlocal queue_wait_ms
                if queue_wait_ms is None:
                    queue_wait_ms = round(max(0.0, seconds) * 1000, 3)

            token = record_queue_wait.set(record_wait)
            try:
                result = await function(*args, **kwargs)
            except BaseException:
                _finish(
                    tool_name,
                    call_id,
                    started_at,
                    tick,
                    None,
                    operation_kind=operation_kind,
                    queue_wait_ms=queue_wait_ms,
                    failed=True,
                )
                raise
            finally:
                record_queue_wait.reset(token)
            return _attach(
                result,
                _finish(
                    tool_name,
                    call_id,
                    started_at,
                    tick,
                    result,
                    operation_kind=operation_kind,
                    queue_wait_ms=queue_wait_ms,
                ),
            )
    else:

        @wraps(function)
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            call_id, started_at, tick = start()
            operation_kind = _operation_kind(tool_name, args, kwargs)
            try:
                result = function(*args, **kwargs)
            except BaseException:
                _finish(tool_name, call_id, started_at, tick, None, operation_kind=operation_kind, failed=True)
                raise
            return _attach(result, _finish(tool_name, call_id, started_at, tick, result, operation_kind=operation_kind))

    wrapped._manager_execution_trace = True  # type: ignore[attr-defined]
    return wrapped


def instrument_manager_tools(server: Any, include_tools: Collection[str] | None = None) -> None:
    manager = getattr(server, "_tool_manager", None)
    registry = getattr(manager, "_tools", None)
    if isinstance(registry, Mapping):
        for name, tool in registry.items():
            if include_tools is not None and name not in include_tools:
                continue
            function = tool.fn
            if name in STORE_BLOCKING_TOOLS and not tool.is_async:
                function = offload_store(function, str(name), workers=getattr(server, "store_workers", None))
                tool.is_async = True
            elif name in BLOCKING_CRM_CARD_TOOLS and not tool.is_async:
                function = offload_crm_cards(function, workers=getattr(server, "store_workers", None))
                tool.is_async = True
            elif name in DROM_BLOCKING_TOOLS and not tool.is_async:
                function = offload_drom(function, str(name))
                tool.is_async = True
            elif (
                name in BLOCKING_READ_TOOLS | BLOCKING_WEB_TOOLS | BLOCKING_CONTROL_TOOLS | BLOCKING_J1_TOOLS
                and not tool.is_async
            ):
                function = offload_read(function, str(name))
                # FastMCP chooses await vs direct invocation using this stored flag.
                # Keep its validated argument model, parameters and context metadata.
                tool.is_async = True
            tool.fn = traced_tool(function, str(name))
    elif isinstance(getattr(server, "tools", None), dict):
        for name, function in server.tools.items():
            if include_tools is not None and name not in include_tools:
                continue
            server.tools[name] = traced_tool(function, str(name))
