"""Narrow CRM Gateway access to the AutoStop parts-store board column.

Customer and vehicle content stays in CRM. This adapter keeps no local copy and
cannot change cards in another column, place orders, or publish Store offers.
"""

from __future__ import annotations

import hashlib
import re
from time import monotonic
from collections.abc import Awaitable, Callable, Mapping
from contextlib import AsyncExitStack, closing
from datetime import timedelta
from functools import lru_cache, partial
from typing import Any, Protocol, cast

import anyio
import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from .config import CrmMcpConnectionConfig, get_crm_mcp_connection_config
from .crm_mcp_web_research import (
    _CachedSchema,
    _SCHEMA_TTL_SECONDS,
    _payload_from_tool_result,
    _run_sync,
    _schema_mismatch,
)

PARTS_STORE_COLUMN = "parts_store"
_RISKS = {"search_cards": "read", "get_card": "read", "create_card": "write", "update_card": "write"}
_SCHEMA_HASH = re.compile(r"[0-9a-f]{16}")
_TIMEOUT_SECONDS = 12.0
_OPERATION_TIMEOUT_SECONDS = 6 * _TIMEOUT_SECONDS
_SCHEMA_MISMATCH = "schema_hash_mismatch_rediscover_capability"
_PRE_DISPATCH_WRITE_WARNINGS = frozenset(
    {
        "agent_gateway_disabled",
        "agent_gateway_raw_disabled",
        "agent_gateway_writes_disabled",
        "maintenance_mode_raw_write_blocked",
        _SCHEMA_MISMATCH,
        "idempotency_key_required_for_raw_write",
        "expected_updated_at_required_reread_exact_card_first",
    }
)
_GATEWAY_WARNINGS = _PRE_DISPATCH_WRITE_WARNINGS | frozenset(
    {
        "capability_not_found",
        "raw_capability_failed",
        "verification_failed_compensation_required",
        "workflow_ledger_close_failed",
    }
)


def _failure(code: str, *, uncertain: bool = False) -> dict[str, Any]:
    return {
        "ok": False,
        "status": "blocked" if not uncertain else "uncertain",
        "error": code,
        "column": PARTS_STORE_COLUMN,
        "outcome_uncertain": uncertain,
    }


def _write_failure(code: str, response: Mapping[str, Any]) -> dict[str, Any]:
    uncertain = response.get("outcome_uncertain") is True or response.get("status") not in {"blocked"}
    result = _failure(code, uncertain=uncertain)
    warnings = response.get("warnings")
    warning = warnings[0] if isinstance(warnings, list) and warnings else response.get("error")
    if isinstance(warning, str) and warning in _GATEWAY_WARNINGS:
        result["gateway_warning"] = warning
    return result


def _is_missing_card_response(payload: Mapping[str, Any], card_id: object) -> bool:
    if (
        not isinstance(card_id, str)
        or not card_id
        or payload.get("ok") is not False
        or payload.get("status") != "failed"
    ):
        return False
    summary = payload.get("summary")
    source = payload.get("data")
    if (
        not isinstance(summary, Mapping)
        or summary.get("name") != "get_card"
        or summary.get("risk") != "read"
        or not isinstance(source, Mapping)
        or source.get("ok") is not False
    ):
        return False
    error = source.get("error")
    details = error.get("details") if isinstance(error, Mapping) and error.get("code") == "not_found" else None
    return isinstance(details, Mapping) and details.get("card_id") == card_id


def _pre_dispatch_write_warning(payload: Mapping[str, Any], name: str, sent_schema_hash: str) -> str | None:
    # These exact CRM Gateway envelopes precede creation of a raw workflow.
    # A generic blocked status can also be returned for an ambiguous action.
    if (
        payload.get("format") != "agent_envelope_v2"
        or payload.get("ok") is not False
        or payload.get("status") != "blocked"
        or payload.get("run_id", False) is not None
        or payload.get("data", False) is not None
        or payload.get("verification") != {}
        or payload.get("outcome_uncertain") is True
    ):
        return None
    warnings = payload.get("warnings")
    if not isinstance(warnings, list) or len(warnings) != 1:
        return None
    warning = warnings[0]
    if not isinstance(warning, str) or warning not in _PRE_DISPATCH_WRITE_WARNINGS:
        return None
    summary = payload.get("summary")
    if warning != _SCHEMA_MISMATCH:
        return warning if summary == {} else None
    if not isinstance(summary, Mapping) or summary.get("name") != name:
        return None
    current_hash = summary.get("current_schema_hash")
    return (
        warning
        if isinstance(current_hash, str) and _SCHEMA_HASH.fullmatch(current_hash) and current_hash != sent_schema_hash
        else None
    )


class CrmPartsStoreTransport(Protocol):
    def invoke(self, name: str, arguments: dict[str, Any], *, idempotency_key: str = "") -> dict[str, Any]: ...


class _AsyncInvoke(Protocol):
    def __call__(
        self, name: str, arguments: dict[str, Any], *, idempotency_key: str = ""
    ) -> Awaitable[dict[str, Any]]: ...


@lru_cache(maxsize=1)
def _read_schemas(_connection_digest: bytes) -> dict[str, _CachedSchema]:
    # Two possible keys. Never retain credentials, requests, results or write schemas.
    return {}


class LoopbackCrmPartsStoreTransport:
    """One session per operation. The gateway checks the exact schema on every dispatch."""

    def __init__(self, config: CrmMcpConnectionConfig) -> None:
        self._config = config
        self._schemas = _read_schemas(hashlib.sha256(f"{config.url}\0{config.bearer_token}".encode()).digest())

    def invoke(self, name: str, arguments: dict[str, Any], *, idempotency_key: str = "") -> dict[str, Any]:
        return self.run(
            lambda call: call(name, arguments, idempotency_key=idempotency_key),
            write=name in _RISKS and _RISKS[name] == "write",
        )

    def run(self, action: Callable[[_AsyncInvoke], Awaitable[dict[str, Any]]], *, write: bool) -> dict[str, Any]:
        try:
            # One deadline includes discovery, optional read refresh and teardown.
            return _run_sync(lambda: self._run_async(action), timeout_seconds=_OPERATION_TIMEOUT_SECONDS)
        except Exception:  # noqa: BLE001 - never expose endpoint, bearer or CRM content
            return _failure("crm_mcp_transport_failed", uncertain=write)

    async def _run_async(self, action: Callable[[_AsyncInvoke], Awaitable[dict[str, Any]]]) -> dict[str, Any]:
        result = None
        write_attempted = False
        try:
            async with AsyncExitStack() as stack:
                # Keep the deadline active through MCP teardown and its background tasks.
                deadline = stack.enter_context(anyio.fail_after(_OPERATION_TIMEOUT_SECONDS))
                session: ClientSession | None = None

                async def invoke(name: str, arguments: dict[str, Any], *, idempotency_key: str = "") -> dict[str, Any]:
                    nonlocal session, write_attempted
                    if not self._config.configured:
                        return _failure("crm_mcp_not_configured")
                    if self._config.error_code:
                        return _failure(self._config.error_code)
                    if name not in _RISKS or not isinstance(arguments, dict):
                        return _failure("crm_capability_not_allowed")
                    is_write = _RISKS[name] == "write"
                    if is_write and not str(idempotency_key or "").strip():
                        return _failure("idempotency_key_required")
                    try:
                        if session is None:
                            session = await self._open_session(stack)
                        cached = self._schemas.get(name)
                        schema_hash = (
                            cached.schema_hash
                            if cached and cached.expires_at > monotonic()
                            else await _capability_schema_hash(session, name)
                        )
                        if schema_hash is None:
                            return _failure("crm_schema_discovery_failed")
                        if not is_write and (not cached or cached.expires_at <= monotonic()):
                            self._schemas[name] = _CachedSchema(schema_hash, monotonic() + _SCHEMA_TTL_SECONDS)
                    except Exception:  # noqa: BLE001 - no raw operation has been attempted
                        return _failure("crm_mcp_transport_failed")
                    if anyio.current_time() >= deadline.deadline:
                        return _failure("crm_mcp_transport_failed")
                    write_attempted |= is_write
                    try:
                        response = await _call_capability(session, schema_hash, name, arguments, idempotency_key)
                        if is_write or response.get("error") != _SCHEMA_MISMATCH:
                            return response
                        self._schemas.pop(name, None)
                        refreshed = await _capability_schema_hash(session, name)
                        if not refreshed or refreshed == schema_hash:
                            return _failure("crm_schema_discovery_failed")
                        self._schemas[name] = _CachedSchema(refreshed, monotonic() + _SCHEMA_TTL_SECONDS)
                        return await _call_capability(session, refreshed, name, arguments, idempotency_key)
                    except Exception:  # noqa: BLE001 - a dispatched write may have completed
                        return _failure("crm_mcp_transport_failed", uncertain=is_write)

                result = await action(invoke)
        except Exception:  # noqa: BLE001 - keep endpoint, bearer and CRM content private
            if result is None:
                return _failure("crm_mcp_transport_failed", uncertain=write_attempted)
            # Teardown cannot invalidate a result already established by readback.
        return result

    async def _open_session(self, stack: AsyncExitStack) -> ClientSession:
        http_client = await stack.enter_async_context(
            httpx.AsyncClient(
                timeout=_TIMEOUT_SECONDS,
                follow_redirects=False,
                headers={"Authorization": f"Bearer {self._config.bearer_token}"},
                trust_env=False,
            )
        )
        read, write, _ = await stack.enter_async_context(
            streamable_http_client(self._config.url, http_client=http_client)
        )
        session = await stack.enter_async_context(ClientSession(read, write))
        with anyio.fail_after(_TIMEOUT_SECONDS):
            await session.initialize()
        return session


async def _capability_schema_hash(session: ClientSession, name: str) -> str | None:
    schema_result = await session.call_tool(
        "get_raw_capability_schema",
        {"name": name},
        read_timeout_seconds=timedelta(seconds=_TIMEOUT_SECONDS),
    )
    schema = _payload_from_tool_result(schema_result)
    summary = schema.get("summary") if isinstance(schema, dict) else None
    data = schema.get("data") if isinstance(schema, dict) else None
    schema_hash = str(summary.get("schema_hash") or "") if isinstance(summary, Mapping) else ""
    if (
        getattr(schema_result, "isError", False)
        or not isinstance(schema, Mapping)
        or schema.get("ok") is not True
        or not isinstance(summary, Mapping)
        or summary.get("name") != name
        or summary.get("risk") != _RISKS[name]
        or not _SCHEMA_HASH.fullmatch(schema_hash)
        or not isinstance(data, Mapping)
        or not isinstance(data.get("input_schema"), Mapping)
    ):
        return None
    return schema_hash


async def _call_capability(
    session: ClientSession, schema_hash: str, name: str, arguments: dict[str, Any], idempotency_key: str
) -> dict[str, Any]:
    call_args: dict[str, Any] = {
        "name": name,
        "arguments": arguments,
        "schema_hash": schema_hash,
        # Full description is required to append without truncating history.
        "allow_large_output": True,
    }
    is_write = _RISKS[name] == "write"
    if is_write:
        call_args["idempotency_key"] = idempotency_key
    result = await session.call_tool(
        "call_raw_capability",
        call_args,
        read_timeout_seconds=timedelta(seconds=_TIMEOUT_SECONDS),
    )
    payload = _payload_from_tool_result(result)
    structured = getattr(result, "structuredContent", None)
    if not is_write and isinstance(structured, dict) and _schema_mismatch(structured, name, schema_hash):
        return _failure(_SCHEMA_MISMATCH)
    if (
        getattr(result, "isError", False)
        or not isinstance(payload, dict)
        or (is_write and payload.get("ok") is not True)
    ):
        # Gateway marks a completed lookup with a missing card as an MCP error.
        structured = getattr(result, "structuredContent", None)
        if (
            name == "get_card"
            and isinstance(structured, Mapping)
            and _is_missing_card_response(structured, arguments.get("card_id"))
        ):
            return _failure("card_not_found")
        if is_write and isinstance(structured, Mapping):
            warning = _pre_dispatch_write_warning(structured, name, schema_hash)
            if warning is not None:
                return _failure(warning)
        return _failure("crm_capability_failed", uncertain=is_write)
    return payload


def _source_data(response: Mapping[str, Any]) -> dict[str, Any]:
    outer = response.get("data")
    inner = outer.get("data") if isinstance(outer, Mapping) else None
    return dict(inner) if isinstance(inner, Mapping) else {}


def _card(response: Mapping[str, Any]) -> dict[str, Any] | None:
    card = _source_data(response).get("card")
    return dict(card) if isinstance(card, Mapping) else None


def _crm_description(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _card_view(card: Mapping[str, Any], *, full: bool) -> dict[str, Any]:
    fields = (
        ("id", "column", "title", "vehicle", "updated_at", "description")
        if full
        else ("id", "column", "title", "vehicle", "updated_at")
    )
    return {field: card[field] for field in fields if field in card}


def parts_store_cards(
    operation: str,
    *,
    transport: CrmPartsStoreTransport | None = None,
    query: str = "",
    limit: int = 30,
    card_id: str = "",
    title: str = "",
    vehicle: str = "",
    description: str = "",
    note: str = "",
    expected_updated_at: str = "",
    idempotency_key: str = "",
) -> dict[str, Any]:
    """List/get/create cards or append one note to an exact parts-store card."""

    action = str(operation or "").strip().lower()
    run = partial(
        _parts_store_cards,
        action,
        query=query,
        limit=limit,
        card_id=card_id,
        title=title,
        vehicle=vehicle,
        description=description,
        note=note,
        expected_updated_at=expected_updated_at,
        idempotency_key=idempotency_key,
    )
    if transport is None:
        return LoopbackCrmPartsStoreTransport(get_crm_mcp_connection_config()).run(
            run, write=action in {"create", "append_note"}
        )

    async def invoke(name: str, arguments: dict[str, Any], *, idempotency_key: str = "") -> dict[str, Any]:
        return transport.invoke(name, arguments, idempotency_key=idempotency_key)

    # The injected transport is synchronous and may own resources bound to
    # the caller's thread. Its adapter completes inline at every await point.
    try:
        with closing(run(invoke)) as card_operation:
            card_operation.send(None)
    except StopIteration as completed:
        return cast(dict[str, Any], completed.value)
    raise RuntimeError("synchronous CRM transport suspended")


async def _parts_store_cards(  # noqa: C901 - one bounded CRUD action router
    action: str,
    invoke: _AsyncInvoke,
    *,
    query: str,
    limit: int,
    card_id: str,
    title: str,
    vehicle: str,
    description: str,
    note: str,
    expected_updated_at: str,
    idempotency_key: str,
) -> dict[str, Any]:
    if action == "list":
        if isinstance(limit, bool) or not isinstance(limit, int):
            return _failure("invalid_limit")
        response = await invoke(
            "search_cards",
            {
                "query": query[:240],
                "column": PARTS_STORE_COLUMN,
                "include_archived": False,
                "limit": max(1, min(limit, 50)),
            },
        )
        if response.get("ok") is not True:
            return _failure("crm_list_failed")
        data = _source_data(response)
        cards = data.get("cards")
        if not isinstance(cards, list):
            return _failure("crm_list_invalid")
        items = [
            _card_view(item, full=False)
            for item in cards
            if isinstance(item, Mapping) and item.get("column") == PARTS_STORE_COLUMN
        ]
        return {
            "ok": True,
            "status": "completed",
            "column": PARTS_STORE_COLUMN,
            "items": items,
            "has_more": bool((data.get("meta") or {}).get("has_more")),
        }

    if action not in {"get", "create", "append_note"}:
        return _failure("unsupported_operation")
    if action == "create":
        if not str(title or "").strip() or not str(idempotency_key or "").strip():
            return _failure("title_and_idempotency_required")
        arguments = {
            "title": title.strip(),
            "vehicle": vehicle.strip(),
            "description": description.strip(),
            "column": PARTS_STORE_COLUMN,
        }
        response = await invoke("create_card", arguments, idempotency_key=idempotency_key)
        if response.get("ok") is not True:
            return _write_failure("crm_create_failed", response)
        created = _card(response)
        created_id = str((created or {}).get("id") or "")
        if not created_id:
            return _failure("crm_create_unverified", uncertain=True)
        readback = await invoke("get_card", {"card_id": created_id})
        actual = _card(readback) if readback.get("ok") is True else None
        # Compare CRM's stored form while preserving the write body and its binding.
        expected_vehicle = " ".join(arguments["vehicle"].split())
        if (
            actual is None
            or actual.get("id") != created_id
            or actual.get("column") != PARTS_STORE_COLUMN
            or actual.get("title") != arguments["title"]
            or actual.get("vehicle") != expected_vehicle
            or actual.get("description") != _crm_description(arguments["description"])
        ):
            return _failure("crm_create_unverified", uncertain=True)
        return {"ok": True, "status": "completed", "column": PARTS_STORE_COLUMN, "card": _card_view(actual, full=True)}

    exact_id = str(card_id or "").strip()
    if not exact_id:
        return _failure("card_id_required")
    read = await invoke("get_card", {"card_id": exact_id})
    if read.get("ok") is False and read.get("error") == "card_not_found":
        return _failure("card_not_found")
    if read.get("ok") is not True:
        return _failure("crm_get_failed")
    current = _card(read)
    if current is None:
        return _failure("crm_get_invalid")
    if current.get("id") != exact_id or current.get("column") != PARTS_STORE_COLUMN:
        return _failure("card_outside_parts_store")
    if action == "get":
        return {"ok": True, "status": "completed", "column": PARTS_STORE_COLUMN, "card": _card_view(current, full=True)}

    clean_note = str(note or "").strip()
    revision = str(current.get("updated_at") or "")
    history = current.get("description")
    if not clean_note or len(clean_note) > 4000 or not revision or not isinstance(history, str):
        return _failure("note_or_card_revision_invalid")
    if expected_updated_at and expected_updated_at != revision:
        return _failure("card_revision_changed")
    if not str(idempotency_key or "").strip():
        return _failure("idempotency_key_required")
    latest_history = _crm_description(history.rstrip())
    canonical_note = _crm_description(clean_note)
    if latest_history == canonical_note or latest_history.endswith(f"\n\n{canonical_note}"):
        return {
            "ok": True,
            "status": "already_present",
            "column": PARTS_STORE_COLUMN,
            "card": _card_view(current, full=True),
        }
    appended = f"{history.rstrip()}\n\n{clean_note}" if history.strip() else clean_note
    response = await invoke(
        "update_card",
        {"card_id": exact_id, "description": appended, "expected_updated_at": revision},
        idempotency_key=idempotency_key,
    )
    if response.get("ok") is not True:
        return _write_failure("crm_append_failed", response)
    readback = await invoke("get_card", {"card_id": exact_id})
    actual = _card(readback) if readback.get("ok") is True else None
    if (
        actual is None
        or actual.get("id") != exact_id
        or actual.get("column") != PARTS_STORE_COLUMN
        or actual.get("description") != _crm_description(appended)
    ):
        return _failure("crm_append_unverified", uncertain=True)
    return {"ok": True, "status": "completed", "column": PARTS_STORE_COLUMN, "card": _card_view(actual, full=True)}
