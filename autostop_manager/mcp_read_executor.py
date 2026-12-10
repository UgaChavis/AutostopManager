"""Bound synchronous MCP backends without blocking the native MCP event loop."""

from __future__ import annotations

from collections.abc import Callable
from contextvars import copy_context
from functools import partial, wraps
import inspect
import time
from typing import Any

from . import mcp_store_executor
from .listing_executor import BoundedListingExecutor, ListingExecutionError, read_execution_deadline

# Process-wide budgets retain cancelled admissions until real workers finish.
# Web/provider work must not consume the local automation controller's capacity.
BLOCKING_READ_TOOLS = frozenset(
    {
        "partsapi_catalog_lookup",
        "decode_vin_vpic",
        "decode_wmi_vpic",
        "benchmark_vin_parts_lookup",
        "vininfo_decode",
        "corgi_decode",
        "public_aftermarket_catalog_lookup",
        "exist_price_lookup",
        "lookup_original_parts",
        "resolve_vin_oem_parts",
        "search_offline_parts_catalogs",
        "lookup_public_automotive_evidence",
        "elcats_catalog_query",
    }
)
_EXECUTOR = BoundedListingExecutor(max_workers=2, max_waiting_calls=2, timeout_seconds=60)
_OFFLINE_CATALOG_EXECUTOR = BoundedListingExecutor(max_workers=1, max_waiting_calls=1, timeout_seconds=60)
BLOCKING_WEB_TOOLS = frozenset(
    {
        "search_web_multi",
        "fetch_page_excerpt",
        "fetch_page_browser",
        "collect_work_price_evidence",
        "estimate_repair_work_cost",
        "verify_oem_candidates_web",
    }
)
BLOCKING_CONTROL_TOOLS = frozenset(
    {"manager_automations", "manager_automation_control", "manager_roles", "manager_role_action"}
)
BLOCKING_CRM_CARD_TOOLS = frozenset({"parts_store_cards"})
_WEB_EXECUTOR = BoundedListingExecutor(max_workers=2, max_waiting_calls=2, timeout_seconds=90)
_CONTROL_EXECUTOR = BoundedListingExecutor(max_workers=2, max_waiting_calls=2, timeout_seconds=30)
BLOCKING_J1_STATUS_TOOLS = frozenset({"j1_research_status"})
_J1_STATUS_EXECUTOR = BoundedListingExecutor(max_workers=1, max_waiting_calls=1, timeout_seconds=30)
BLOCKING_J1_REPORT_TOOLS = frozenset({"j1_research_report"})
_J1_REPORT_EXECUTOR = BoundedListingExecutor(max_workers=1, max_waiting_calls=1, timeout_seconds=30)
BLOCKING_J1_RESULTS_TOOLS = frozenset({"j1_research_results"})
_J1_RESULTS_EXECUTOR = BoundedListingExecutor(max_workers=1, max_waiting_calls=1, timeout_seconds=30)
BLOCKING_J1_DOCUMENT_TOOLS = frozenset({"j1_research_document"})
_J1_DOCUMENT_EXECUTOR = BoundedListingExecutor(max_workers=1, max_waiting_calls=1, timeout_seconds=30)
BLOCKING_J1_ADD_QUERIES_TOOLS = frozenset({"j1_research_add_queries"})
_J1_ADD_QUERIES_EXECUTOR = BoundedListingExecutor(max_workers=1, max_waiting_calls=1, timeout_seconds=30)
BLOCKING_J1_CANCEL_TOOLS = frozenset({"j1_research_cancel"})
_J1_CANCEL_EXECUTOR = BoundedListingExecutor(max_workers=1, max_waiting_calls=1, timeout_seconds=30)
BLOCKING_J1_START_TOOLS = frozenset({"j1_research_start", "j1_research_sources"})
_J1_START_EXECUTOR = BoundedListingExecutor(max_workers=1, max_waiting_calls=1, timeout_seconds=30)
BLOCKING_J1_RECORD_FACTS_TOOLS = frozenset({"j1_research_record_facts"})
_J1_RECORD_FACTS_EXECUTOR = BoundedListingExecutor(max_workers=1, max_waiting_calls=1, timeout_seconds=30)
BLOCKING_J1_VIN_START_TOOLS = frozenset({"j1_research_vin"})
_J1_VIN_START_EXECUTOR = BoundedListingExecutor(max_workers=1, max_waiting_calls=1, timeout_seconds=30)


def begin_j1_shutdown() -> tuple[BoundedListingExecutor, ...]:
    """Close J1 admissions and return the actual process-wide pools to await."""
    pools = (
        _J1_STATUS_EXECUTOR,
        _J1_REPORT_EXECUTOR,
        _J1_RESULTS_EXECUTOR,
        _J1_DOCUMENT_EXECUTOR,
        _J1_ADD_QUERIES_EXECUTOR,
        _J1_CANCEL_EXECUTOR,
        _J1_START_EXECUTOR,
        _J1_RECORD_FACTS_EXECUTOR,
        _J1_VIN_START_EXECUTOR,
    )
    for pool in pools:
        pool.begin_drain()
    return pools


def _execution_failure(tool_name: str, error: ListingExecutionError) -> dict[str, Any]:
    result: dict[str, Any]
    if (
        tool_name
        in BLOCKING_J1_STATUS_TOOLS | BLOCKING_J1_REPORT_TOOLS | BLOCKING_J1_RESULTS_TOOLS | BLOCKING_J1_DOCUMENT_TOOLS
    ):
        # Routing to a general/VIN job itself requires state access. A transport
        # refusal must not route, echo inputs or claim that housekeeping rolled back.
        reason = {
            "provider_busy": "busy",
            "provider_wait_timeout": "wait_timeout",
            "provider_execution_failed": "execution_failed",
            "provider_executor_unavailable": "executor_unavailable",
            "provider_executor_draining": "executor_draining",
        }.get(error.code, "executor_unavailable")
        result = {
            "ok": False,
            "schema": "autostop.j1.report.v1" if tool_name in BLOCKING_J1_REPORT_TOOLS else "autostop.j1.research.v1",
            "error": {
                "code": "j1_report_executor_unavailable"
                if tool_name in BLOCKING_J1_REPORT_TOOLS
                else "j1_results_executor_unavailable"
                if tool_name in BLOCKING_J1_RESULTS_TOOLS
                else "j1_document_executor_unavailable"
                if tool_name in BLOCKING_J1_DOCUMENT_TOOLS
                else "j1_status_executor_unavailable",
                "reason": reason,
            },
            "outcome_uncertain": error.adapter_started,
        }
    elif tool_name in BLOCKING_J1_ADD_QUERIES_TOOLS | BLOCKING_J1_CANCEL_TOOLS:
        # These mutations must not borrow each other's admission capacity. A
        # refusal cannot route state or infer that a started write rolled back.
        reason = {
            "provider_busy": "busy",
            "provider_wait_timeout": "wait_timeout",
            "provider_execution_failed": "execution_failed",
            "provider_executor_unavailable": "executor_unavailable",
            "provider_executor_draining": "executor_draining",
        }.get(error.code, "executor_unavailable")
        result = {
            "ok": False,
            "schema": "autostop.j1.research.v1",
            "error": {
                "code": "j1_add_queries_executor_unavailable"
                if tool_name in BLOCKING_J1_ADD_QUERIES_TOOLS
                else "j1_cancel_executor_unavailable",
                "reason": reason,
            },
            "outcome_uncertain": error.adapter_started,
        }
    elif tool_name in BLOCKING_J1_START_TOOLS | BLOCKING_J1_RECORD_FACTS_TOOLS:
        # The tool name fixes the schema without inspecting state or inputs.
        # A started start/write may have committed even when its caller failed.
        reason = {
            "provider_busy": "busy",
            "provider_wait_timeout": "wait_timeout",
            "provider_execution_failed": "execution_failed",
            "provider_executor_unavailable": "executor_unavailable",
            "provider_executor_draining": "executor_draining",
        }.get(error.code, "executor_unavailable")
        result = {
            "ok": False,
            "schema": "autostop.j1.research.v1"
            if tool_name in BLOCKING_J1_START_TOOLS
            else "autostop.j1.vin_research.v1",
            "error": {
                "code": f"{tool_name.replace('j1_research_', 'j1_')}_executor_unavailable"
                if tool_name in BLOCKING_J1_START_TOOLS
                else "j1_record_facts_executor_unavailable",
                "reason": reason,
            },
            "outcome_uncertain": error.adapter_started,
        }
    elif tool_name in BLOCKING_J1_VIN_START_TOOLS:
        # VIN start has a known schema; refusal must not inspect private state.
        reason = {
            "provider_busy": "busy",
            "provider_wait_timeout": "wait_timeout",
            "provider_execution_failed": "execution_failed",
            "provider_executor_unavailable": "executor_unavailable",
            "provider_executor_draining": "executor_draining",
        }.get(error.code, "executor_unavailable")
        result = {
            "ok": False,
            "schema": "autostop.j1.vin_research.v1",
            "error": {"code": "j1_vin_executor_unavailable", "reason": reason},
            "outcome_uncertain": error.adapter_started,
        }
    elif tool_name in BLOCKING_CONTROL_TOOLS:
        result = {"ok": False, "error": "automation_control_unavailable"}
        if tool_name == "manager_role_action":
            result.update(
                request_dispatched=None if error.adapter_started else False,
                outcome_uncertain=error.adapter_started,
                readback_required=error.adapter_started,
                readback_verified=False,
            )
    elif tool_name in {"collect_work_price_evidence", "estimate_repair_work_cost", "verify_oem_candidates_web"}:
        # Once a worker starts, its still-running network/attempt counts are unknown.
        # These failures are constructed before domain validation: no input echo.
        execution: dict[str, Any] = {
            "network_calls": None if error.adapter_started else 0,
            "attempts": None if error.adapter_started else [],
        }
        if tool_name == "collect_work_price_evidence":
            from .automotive_contracts import result as automotive_result

            result = automotive_result(
                tool_name, "provider_error", {}, missing_fields=["work_price_evidence"], warnings=[error.code]
            )
            result.update(error=error.code, execution=execution)
        elif tool_name == "verify_oem_candidates_web":
            result = {
                "ok": False,
                "schema": "OemCandidatePublicEvidenceV1",
                "mode": "read_only_public_web_verification",
                "status": "public_search_provider_failed",
                "error": error.code,
                "input_context": {},
                "source_routes": [],
                "candidate_evidence": [],
                "conflicts": [],
                "manual_actions": [],
                "warnings": [error.code],
                "privacy": {"vin_input_supported": False, "writes_crm": False, "creates_orders": False},
                "execution": execution,
            }
        else:
            result = {
                "ok": False,
                "outcome": "provider_error",
                "error": error.code,
                "read_only": True,
                "crm_write_allowed": False,
                "execution": execution,
            }
    elif tool_name in BLOCKING_WEB_TOOLS:
        from .web_research_gateway import _gateway_failure_response, _page_failure

        if tool_name == "search_web_multi":
            # The backend has not validated the input: never echo it on refusal.
            result = _gateway_failure_response(
                query="", vin_redacted=False, capability=tool_name, allowed_domains=[], provider_order=[]
            )
            result["adapter"] = "manager_mcp_executor"
            result["error"] = {"code": error.code, "retryable": False}
        else:
            result = _page_failure(tool_name, code=error.code, retryable=False)
    else:
        result = {"ok": False, "outcome": "provider_error", "error": error.code}
    return {
        **result,
        "stage": error.stage,
        "adapter_started": error.adapter_started,
        "adapter_may_continue": error.adapter_may_continue,
        "retry_attempted": False,
        "retryable": False,
    }


def offload_read(function: Callable[..., Any], tool_name: str = "") -> Callable[..., Any]:
    """Preserve the callable signature; SDK validation still happens before admission."""

    @wraps(function)
    async def wrapped(*args: Any, **kwargs: Any) -> Any:
        deadline_token = None
        if tool_name == "collect_work_price_evidence":
            from .automotive_contracts import finite_number

            arguments = inspect.signature(function).bind(*args, **kwargs)
            arguments.apply_defaults()
            budget = finite_number(arguments.arguments.get("deadline_seconds", 20), minimum=0.1)
            # Invalid budgets remain domain validation failures, without acquisition.
            if budget is not None and budget <= 60:
                deadline_token = read_execution_deadline.set(time.monotonic() + budget)
        context = copy_context()
        pool = (
            _J1_VIN_START_EXECUTOR
            if tool_name in BLOCKING_J1_VIN_START_TOOLS
            else _J1_RECORD_FACTS_EXECUTOR
            if tool_name in BLOCKING_J1_RECORD_FACTS_TOOLS
            else _J1_START_EXECUTOR
            if tool_name in BLOCKING_J1_START_TOOLS
            else _J1_CANCEL_EXECUTOR
            if tool_name in BLOCKING_J1_CANCEL_TOOLS
            else _J1_ADD_QUERIES_EXECUTOR
            if tool_name in BLOCKING_J1_ADD_QUERIES_TOOLS
            else _J1_DOCUMENT_EXECUTOR
            if tool_name in BLOCKING_J1_DOCUMENT_TOOLS
            else _J1_RESULTS_EXECUTOR
            if tool_name in BLOCKING_J1_RESULTS_TOOLS
            else _J1_REPORT_EXECUTOR
            if tool_name in BLOCKING_J1_REPORT_TOOLS
            else _J1_STATUS_EXECUTOR
            if tool_name in BLOCKING_J1_STATUS_TOOLS
            else _CONTROL_EXECUTOR
            if tool_name in BLOCKING_CONTROL_TOOLS
            else _WEB_EXECUTOR
            if tool_name in BLOCKING_WEB_TOOLS
            else _OFFLINE_CATALOG_EXECUTOR
            if tool_name == "search_offline_parts_catalogs"
            else _EXECUTOR
        )
        try:
            return await pool.run(partial(context.run, function, *args, **kwargs))
        except ListingExecutionError as error:
            return _execution_failure(tool_name, error)
        finally:
            if deadline_token is not None:
                read_execution_deadline.reset(deadline_token)

    return wrapped


def offload_crm_cards(
    function: Callable[..., Any], workers: mcp_store_executor.StoreWorkers | None = None
) -> Callable[..., Any]:
    """Reuse bounded server workers, retaining serialized CRM writes and readback capacity."""
    signature = inspect.signature(function)

    @wraps(function)
    async def wrapped(*args: Any, **kwargs: Any) -> Any:
        arguments = signature.bind(*args, **kwargs)
        arguments.apply_defaults()
        read_only = arguments.arguments.get("operation") in {"list", "get"}
        # Keep the former loop's write order without locking inside an already
        # started worker. Queued cancellation must prevent adapter invocation.
        if workers is None:
            pool = mcp_store_executor._READ_EXECUTOR if read_only else mcp_store_executor._STATEFUL_EXECUTOR
        else:
            pool = workers.reads if read_only else workers.stateful
        context = copy_context()
        try:
            return await pool.run(partial(context.run, function, *args, **kwargs))
        except ListingExecutionError as error:
            uncertain = not read_only and error.adapter_started
            return {
                "ok": False,
                "status": "uncertain" if uncertain else "blocked",
                "error": {
                    "provider_busy": "crm_executor_busy",
                    "provider_wait_timeout": "crm_executor_wait_timeout",
                    "provider_executor_unavailable": "crm_executor_unavailable",
                    "provider_executor_draining": "crm_executor_draining",
                    "provider_execution_failed": "crm_executor_failed",
                }[error.code],
                "column": "parts_store",
                "outcome_uncertain": uncertain,
                "request_dispatched": None if error.adapter_started else False,
                "readback_required": uncertain,
                "readback_verified": False,
                "stage": error.stage,
                "adapter_started": error.adapter_started,
                "adapter_may_continue": error.adapter_may_continue,
                "retry_attempted": False,
                "retryable": False,
            }

    return wrapped
