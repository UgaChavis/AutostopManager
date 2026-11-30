from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from .mcp_contract import validate_manager_mcp_surface
from .mcp_results import payload_from_tool_result as _payload_from_tool_result


DEFAULT_MANAGER_MCP_URL = "http://127.0.0.1:41931/mcp"
# Use VIN-compatible characters so the dry-run resolver reaches VINdecode.
SYNTHETIC_IDENTIFIER = "SYNTHETCVVN000001"
GLOW_PLUG_QUERY = "свечи накаливания"
BROWSER_SMOKE_URL = "https://example.com/"
BROWSER_CHECK_TIMEOUT_SECONDS = 90.0
MAX_TOOL_LIST_PAGES = 64
# These tools can change Manager or Store state even when a particular call
# only reads or previews. Check the serialized live annotations as well as the
# input schemas so an older deployment cannot silently advertise them as reads.
EFFECTFUL_TOOL_ANNOTATIONS: dict[str, dict[str, bool]] = {
    "manager_automations": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    "manager_automation_control": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    "j1_research_status": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    "j1_research_results": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    "j1_research_report": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    "j1_research_cancel": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    "j1_research_document": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    "j1_research_vin": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": True,
    },
    "j1_research_record_facts": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    "j1_research_sources": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
    "j1_research_start": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": True,
    },
    "j1_research_add_queries": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": True,
    },
    "store_digest": {
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    },
    "store_management_action": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": True,
        "openWorldHint": False,
    },
    "store_quote_conductor": {
        "readOnlyHint": False,
        "destructiveHint": True,
        "idempotentHint": False,
        "openWorldHint": False,
    },
}


def _safe_url(value: str) -> str:
    """Keep diagnostics useful without retaining query parameters or credentials."""

    try:
        parsed = urlsplit(value)
        return urlunsplit((parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], parsed.path or "/", "", ""))
    except ValueError:
        return "invalid_url"


def classify_transport_exception(exc: BaseException) -> str:
    """Classify the transport layer without exposing raw exception text."""

    nested = getattr(exc, "exceptions", ())
    if isinstance(nested, tuple) and nested:
        nested_classes = {classify_transport_exception(item) for item in nested}
        for failure_class in ("transport_auth_failure", "tool_not_registered", "transport_route_unavailable"):
            if failure_class in nested_classes:
                return failure_class
    status_code = getattr(getattr(exc, "response", None), "status_code", None)
    if status_code is None:
        status_code = getattr(exc, "status_code", None)
    if status_code in {401, 403}:
        return "transport_auth_failure"
    if status_code == 404:
        return "transport_route_unavailable"
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout, httpx.NetworkError)):
        return "transport_route_unavailable"
    message = str(exc).casefold()
    if any(token in message for token in ("401", "403", "unauthorized", "forbidden")):
        return "transport_auth_failure"
    if "-32601" in message or "unknown tool" in message or "tool not found" in message:
        return "tool_not_registered"
    if any(token in message for token in ("404", "connection refused", "not found", "no route to host")):
        return "transport_route_unavailable"
    return "transport_failure"


def _payload_contains(payload: Any, marker: str) -> bool:
    try:
        return marker in json.dumps(payload, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return True


async def _list_all_tools(session: ClientSession) -> list[Any]:
    tools: list[Any] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    for _ in range(MAX_TOOL_LIST_PAGES):
        page = await session.list_tools(cursor=cursor)
        tools.extend(page.tools)
        cursor = page.nextCursor
        if not cursor:
            return tools
        if cursor in seen_cursors:
            raise ValueError("manager_mcp_tools_pagination_cycle")
        seen_cursors.add(cursor)
    raise ValueError("manager_mcp_tools_pagination_limit")


def _effectful_annotation_mismatches(tools: list[Any]) -> list[str]:
    mismatches = []
    for tool in tools:
        name = str(getattr(tool, "name", ""))
        expected = EFFECTFUL_TOOL_ANNOTATIONS.get(name)
        if expected is None:
            continue
        annotations = getattr(tool, "annotations", None)
        if any(getattr(annotations, field, None) is not value for field, value in expected.items()):
            mismatches.append(name)
    return sorted(set(mismatches))


async def _call(
    session: ClientSession, name: str, arguments: dict[str, Any], *, timeout: float
) -> tuple[bool, dict[str, Any] | None]:
    # The SDK's response timeout starts after send; include writer backpressure.
    async with asyncio.timeout(timeout):
        result = await session.call_tool(name, arguments, read_timeout_seconds=timedelta(seconds=timeout))
    return bool(getattr(result, "isError", False)), _payload_from_tool_result(result)


def _tool_error_check(is_error: bool, payload: dict[str, Any] | None) -> bool:
    return not is_error and isinstance(payload, dict)


def _store_order_read_check(is_error: bool, payload: dict[str, Any] | None) -> dict[str, Any]:
    """Summarize the adapter result without retaining an order or provider error text."""

    data = payload or {}
    items = data.get("items")
    ok = (
        _tool_error_check(is_error, payload)
        and data.get("ok") is True
        and isinstance(items, list)
        and len(items) <= 1
        and all(isinstance(item, Mapping) for item in items)
    )
    if ok:
        return {"ok": True, "diagnostic": "ok" if items else "store_order_sample_empty"}
    summary = data.get("summary")
    schema_invalid = isinstance(summary, Mapping) and summary.get("error_code") == "store_response_schema_invalid"
    return {
        "ok": False,
        "diagnostic": "store_response_schema_invalid" if schema_invalid else "store_order_read_unavailable",
    }


async def _check_store(session: ClientSession, report: dict[str, Any], *, timeout: float, include_owner: bool) -> str:
    checks = report["checks"]
    readiness_tools: list[tuple[str, dict[str, Any]]] = [("store_runtime_status", {"live": True})]
    if include_owner:
        readiness_tools.append(("store_owner_capabilities", {"limit": 1}))
    for name, arguments in readiness_tools:
        tool_error, payload = await _call(session, name, arguments, timeout=timeout)
        checks[name] = {"ok": _tool_error_check(tool_error, payload) and (payload or {}).get("ok") is True}
    if not all(checks[name]["ok"] for name, _ in readiness_tools):
        return "store_connection_unavailable"

    report["privacy"]["store_order_read_attempted"] = True
    order_error, order_payload = await _call(
        session, "store_search", {"entity": "store_order", "limit": 1}, timeout=timeout
    )
    order_check = _store_order_read_check(order_error, order_payload)
    checks["store_order_search"] = order_check
    return "ok" if order_check["ok"] else str(order_check["diagnostic"])


async def async_probe_manager_mcp(
    url: str = DEFAULT_MANAGER_MCP_URL,
    *,
    timeout: float = 10.0,
    provider_failure_check: bool = False,
    store_check: bool = False,
    browser_check: bool = False,
    metadata_only: bool = False,
    store_release_check: bool = False,
) -> dict[str, Any]:
    """Probe native MCP with synthetic requests and an optional bounded Store read.

    Results are deliberately summarized: endpoint shape, tool names, hashes,
    statuses and failure classes are retained; input identifiers, response
    bodies, provider URLs, credentials and exception strings are not.
    Metadata-only mode stops after handshake, schema and annotation checks.
    Store release mode adds a live readiness check and a one-order read.
    """

    safe_url = _safe_url(url)
    report: dict[str, Any] = {
        "ok": False,
        "endpoint": safe_url,
        "diagnostic": "transport_failure",
        "checks": {},
        "privacy": {
            "synthetic_inputs_only": True,
            "raw_identifier_returned": False,
            "secret_exposed": False,
            "raw_provider_response_retained": False,
            "store_order_read_attempted": False,
        },
    }
    limited_probe = metadata_only or store_release_check
    if limited_probe:
        report["mode"] = "store_release_check" if store_release_check else "metadata_only"
    extended_checks = provider_failure_check or store_check or browser_check
    if (limited_probe and extended_checks) or (metadata_only and store_release_check):
        return {**report, "diagnostic": "invalid_probe_options"}
    if not (0 < timeout <= 90):
        return {**report, "diagnostic": "invalid_timeout"}

    transport_timeout = max(timeout, BROWSER_CHECK_TIMEOUT_SECONDS) if browser_check else timeout
    transport_options = {"terminate_on_close": False} if limited_probe else {}
    try:
        async with httpx.AsyncClient(timeout=transport_timeout, follow_redirects=False) as http_client:
            async with streamable_http_client(url, http_client=http_client, **transport_options) as (read, write, _):
                async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=timeout)) as session:
                    async with asyncio.timeout(timeout):
                        initialized = await session.initialize()
                        await session.send_ping()
                    server_info = getattr(initialized, "serverInfo", None)
                    report["checks"]["native_ping"] = {
                        "ok": True,
                        "server_name": str(getattr(server_info, "name", "")) or None,
                    }

                    async with asyncio.timeout(timeout):
                        listed_tools = await _list_all_tools(session)
                    tool_schemas = {
                        str(tool.name): getattr(tool, "inputSchema", None)
                        for tool in listed_tools
                        if getattr(tool, "name", None)
                    }
                    contract = validate_manager_mcp_surface(tool_schemas)
                    duplicate_tools = len(tool_schemas) != len(listed_tools)
                    if duplicate_tools and contract.get("ok"):
                        contract = {
                            **contract,
                            "ok": False,
                            "diagnostic": "tool_not_registered",
                            "warnings": ["manager_mcp_transport_duplicate_tool_name"],
                        }
                    annotation_tools_checked = (
                        sum(str(getattr(tool, "name", "")) in EFFECTFUL_TOOL_ANNOTATIONS for tool in listed_tools)
                        if contract.get("ok")
                        else 0
                    )
                    annotation_mismatches = _effectful_annotation_mismatches(listed_tools) if contract.get("ok") else []
                    if annotation_mismatches:
                        contract = {
                            **contract,
                            "ok": False,
                            "diagnostic": "annotation_mismatch",
                            "warnings": ["manager_mcp_effect_annotations_mismatch"],
                        }
                    report["checks"]["tools_list"] = {
                        "ok": bool(contract.get("ok")),
                        "diagnostic": contract.get("diagnostic"),
                        "tool_count": len(listed_tools),
                        "expected_tool_count": contract.get("expected_tool_count"),
                        "schema_fingerprint": contract.get("registered_schema_fingerprint"),
                        "missing_registered_tools": contract.get("missing_registered_tools", []),
                        "unexpected_registered_tools": contract.get("unexpected_registered_tools", []),
                        "effectful_annotations_checked": annotation_tools_checked,
                        "annotation_mismatch_tools": annotation_mismatches,
                        "warnings": contract.get("warnings", []),
                    }
                    if not contract.get("ok"):
                        report["diagnostic"] = str(contract.get("diagnostic") or "tool_not_registered")
                        return report
                    if metadata_only:
                        # Keep the original report failed until context cleanup succeeds.
                        return {**report, "ok": True, "diagnostic": "ok"}
                    if store_release_check:
                        diagnostic = await _check_store(session, report, timeout=timeout, include_owner=False)
                        return {**report, "ok": diagnostic == "ok", "diagnostic": diagnostic}

                    status_error, status = await _call(
                        session, "catalog_provider_status", {"stage": "catalog_cross"}, timeout=timeout
                    )
                    status_payload = status or {}
                    status_ok = _tool_error_check(status_error, status) and status_payload.get("ok") is True
                    report["checks"]["catalog_provider_status"] = {
                        "ok": status_ok,
                        "provider_count": len(status_payload.get("providers") or []),
                        "stage": status_payload.get("stage"),
                    }
                    if not status_ok:
                        report["diagnostic"] = "tool_invocation_failure"
                        return report

                    resolver_error, resolver = await _call(
                        session,
                        "resolve_vin_oem_parts",
                        {
                            "identifier": SYNTHETIC_IDENTIFIER,
                            "requested_part": GLOW_PLUG_QUERY,
                            "dry_run": True,
                            "live_vpic": False,
                            "live_partsapi_identity": False,
                            "live_partsapi_oem": False,
                        },
                        timeout=timeout,
                    )
                    resolver_payload = resolver or {}
                    resolver_status = resolver_payload.get("status")
                    resolver_calls = resolver_payload.get("calls")
                    has_vin_decode_dry_run = isinstance(resolver_calls, list) and any(
                        isinstance(call, Mapping)
                        and call.get("operation") == "vin_decode"
                        and call.get("dry_run") is True
                        for call in resolver_calls
                    )
                    resolver_ok = (
                        _tool_error_check(resolver_error, resolver)
                        and bool(resolver_status)
                        and has_vin_decode_dry_run
                        and not bool(resolver_payload.get("oem_candidates"))
                        and int(resolver_payload.get("live_call_count") or 0) == 0
                    )
                    raw_identifier_returned = _payload_contains(resolver, SYNTHETIC_IDENTIFIER)
                    report["checks"]["synthetic_resolver"] = {
                        "ok": resolver_ok and not raw_identifier_returned,
                        "diagnostic": "vin_decode_dry_run" if has_vin_decode_dry_run else "resolver_failed",
                        "status": resolver_status,
                        "live_call_count": int(resolver_payload.get("live_call_count") or 0) if resolver else None,
                        "oem_candidate_count": len(resolver_payload.get("oem_candidates") or []) if resolver else 0,
                    }
                    if raw_identifier_returned:
                        report["privacy"]["raw_identifier_returned"] = True
                    if not resolver_ok or raw_identifier_returned:
                        report["diagnostic"] = (
                            "vin_decode_dry_run_failed"
                            if _tool_error_check(resolver_error, resolver)
                            else "tool_invocation_failure"
                        )
                        return report

                    if provider_failure_check:
                        provider_error, provider = await _call(
                            session,
                            "partsapi_catalog_lookup",
                            {
                                "operation": "vin_decode",
                                "identifier": SYNTHETIC_IDENTIFIER,
                                "timeout": 0,
                                "max_attempts": 1,
                                "dry_run": False,
                            },
                            timeout=timeout,
                        )
                        provider_payload = provider or {}
                        provider_failure_class = provider_payload.get("failure_class")
                        provider_ok = (
                            _tool_error_check(provider_error, provider)
                            and provider_payload.get("ok") is False
                            and bool(provider_failure_class)
                            and provider_payload.get("requires_fallback") is True
                        )
                        raw_provider_identifier = _payload_contains(provider, SYNTHETIC_IDENTIFIER)
                        report["checks"]["provider_failure"] = {
                            "ok": provider_ok and not raw_provider_identifier,
                            "diagnostic": "provider_failure" if provider_ok else "tool_invocation_failure",
                            "failure_class": provider_failure_class,
                            "outcome": provider_payload.get("outcome"),
                            "attempt_count": int(provider_payload.get("attempt_count") or 0) if provider else None,
                        }
                        if raw_provider_identifier:
                            report["privacy"]["raw_identifier_returned"] = True
                        if not provider_ok or raw_provider_identifier:
                            report["diagnostic"] = "provider_failure" if provider_ok else "tool_invocation_failure"
                            return report
                    if store_check:
                        diagnostic = await _check_store(session, report, timeout=timeout, include_owner=True)
                        if diagnostic != "ok":
                            report["diagnostic"] = diagnostic
                            return report
                    if browser_check:
                        browser_timeout = max(timeout, BROWSER_CHECK_TIMEOUT_SECONDS)
                        browser_error, browser = await _call(
                            session,
                            "fetch_page_browser",
                            {"url": BROWSER_SMOKE_URL, "max_chars": 500, "wait_ms": 0},
                            timeout=browser_timeout,
                        )
                        browser_payload = browser or {}
                        browser_ok = (
                            _tool_error_check(browser_error, browser)
                            and browser_payload.get("ok") is True
                            and browser_payload.get("capability") == "fetch_page_browser"
                            and browser_payload.get("read_only") is True
                            and browser_payload.get("mode") == "browser"
                            and browser_payload.get("domain") == "example.com"
                            and bool(browser_payload.get("excerpt"))
                        )
                        report["checks"]["fetch_page_browser"] = {
                            "ok": browser_ok,
                            "mode": browser_payload.get("mode"),
                            "domain": browser_payload.get("domain"),
                            "has_excerpt": bool(browser_payload.get("excerpt")),
                        }
                        if not browser_ok:
                            report["diagnostic"] = "browser_renderer_unavailable"
                            return report
    except Exception as exc:  # noqa: BLE001 - error text can contain transport details; report only its safe class.
        report["diagnostic"] = classify_transport_exception(exc)
        report["checks"]["transport"] = {"ok": False, "exception_type": type(exc).__name__}
        return report

    report["ok"] = True
    report["diagnostic"] = "ok"
    return report


def probe_manager_mcp(
    url: str = DEFAULT_MANAGER_MCP_URL,
    *,
    timeout: float = 10.0,
    provider_failure_check: bool = False,
    store_check: bool = False,
    browser_check: bool = False,
    metadata_only: bool = False,
    store_release_check: bool = False,
) -> dict[str, Any]:
    """Synchronous CLI entry point for the safe native endpoint probe."""

    return asyncio.run(
        async_probe_manager_mcp(
            url,
            timeout=timeout,
            provider_failure_check=provider_failure_check,
            store_check=store_check,
            browser_check=browser_check,
            metadata_only=metadata_only,
            store_release_check=store_release_check,
        )
    )
