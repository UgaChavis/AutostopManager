from __future__ import annotations

import asyncio
import json
import threading

import pytest
from mcp.server.fastmcp import FastMCP

from autostop_manager import mcp_telemetry
from autostop_manager.listing_executor import BoundedListingExecutor
from autostop_manager.mcp_store_executor import StoreWorkers


@pytest.mark.parametrize(
    ("tool_name", "operation", "operation_kind"),
    [
        ("store_quote_conductor", " Status ", "store_quote_conductor.status"),
        ("store_quote_conductor", "evidence", "store_quote_conductor.evidence"),
        ("store_quote_conductor", "handoff", "store_quote_conductor.handoff"),
        ("store_quote_conductor", "list", "store_quote_conductor"),
        ("parts_store_cards", "list", "parts_store_cards.list"),
        ("parts_store_cards", "publish", "parts_store_cards"),
    ],
)
def test_timing_labels_only_supported_tool_operations(monkeypatch, caplog, tool_name, operation, operation_kind):
    monkeypatch.setattr(mcp_telemetry.LOGGER, "propagate", True)
    tool = mcp_telemetry.traced_tool(lambda operation: {"ok": True}, tool_name)
    tool(operation=operation)
    end = json.loads(caplog.records[-1].message)
    assert end["operation_kind"] == operation_kind


def test_timing_preserves_store_drain_rejection(monkeypatch, caplog):
    monkeypatch.setattr(mcp_telemetry.LOGGER, "propagate", True)
    workers = StoreWorkers()
    server = FastMCP("synthetic-store-drain-telemetry")
    server.store_workers = workers

    def search(entity: str) -> dict:
        pytest.fail("The worker must decline the read before calling Store")

    server.tool(name="store_search")(search)
    mcp_telemetry.instrument_manager_tools(server)
    workers.begin_drain()
    try:
        result = asyncio.run(server._tool_manager._tools["store_search"].run({"entity": "store_sourcing_offer"}))
    finally:
        workers.close()

    assert result["summary"]["error_code"] == "store_executor_draining"
    end = json.loads(caplog.records[-1].message)
    assert end["result_code"] == "store_executor_draining"


@pytest.mark.parametrize(
    ("warnings", "code"),
    [
        (["sourcing_provider_deadline_exceeded"], "sourcing_provider_deadline_exceeded"),
        (["sourcing_provider_capacity_exhausted"], "sourcing_provider_capacity_exhausted"),
        (["armtek_stock_quantity_unverified", "private warning", "armtek_rate_limited"], "armtek_rate_limited"),
    ],
)
def test_store_timing_preserves_partial_supplier_reason(monkeypatch, caplog, warnings, code):
    monkeypatch.setattr(mcp_telemetry.LOGGER, "propagate", True)

    def search(entity: str) -> dict:
        return {"ok": True, "items": [], "warnings": warnings}

    result = mcp_telemetry.traced_tool(search, "store_search")(entity="store_sourcing_offer")
    assert result["ok"] is True
    assert result["warnings"] == warnings
    logs = [record.message for record in caplog.records if record.name == mcp_telemetry.LOGGER.name]
    assert logs and all("private" not in row for row in logs)
    end = json.loads(logs[-1])
    assert end["operation_kind"] == "supplier_search"
    assert end["result_code"] == code


def test_store_timing_logs_queue_wait_and_attempts_without_call_contents(monkeypatch, caplog):
    monkeypatch.setattr(mcp_telemetry.LOGGER, "propagate", True)
    workers = StoreWorkers(reads=BoundedListingExecutor(max_workers=1, max_waiting_calls=1, timeout_seconds=5))
    release = threading.Event()
    entered = threading.Event()

    def search(entity: str, query: str) -> dict:
        if query == "private-first-article":
            entered.set()
            assert release.wait(5)
            return {"ok": True, "items": []}
        return {
            "ok": False,
            "summary": {"error_code": "AGENT_FEATURE_DISABLED", "message": "private message"},
            "meta": {"attempt_count": 2, "credential": "private credential"},
            "warnings": ["private warning"],
        }

    server = FastMCP("synthetic-store-telemetry")
    server.store_workers = workers
    server.tool(name="store_search")(search)
    mcp_telemetry.instrument_manager_tools(server)
    tool = server._tool_manager._tools["store_search"]

    async def run():
        first = asyncio.create_task(tool.run({"entity": "store_sourcing_offer", "query": "private-first-article"}))
        second = None
        try:
            async with asyncio.timeout(2):
                while not entered.is_set():
                    await asyncio.sleep(0.001)
                second = asyncio.create_task(
                    tool.run({"entity": "store_sourcing_offer", "query": "private-second-article"})
                )
                while workers.status()["pending"]["read"] < 2:
                    await asyncio.sleep(0.001)
                await asyncio.sleep(0.02)
                assert not second.done()
                release.set()
                return await second
        finally:
            release.set()
            await asyncio.gather(first, *([second] if second is not None else []))

    try:
        result = asyncio.run(run())
    finally:
        workers.close()

    trace = result["tool_execution"]
    assert trace["attempt_count"] == 2
    assert "queue_wait_ms" not in trace
    logs = [record.message for record in caplog.records if record.name == mcp_telemetry.LOGGER.name]
    assert logs and all("private" not in row for row in logs)
    end = next(row for row in map(json.loads, logs) if row["event"] == "mcp_tool_end" and row["outcome"] == "error")
    assert end["operation_kind"] == "supplier_search"
    assert end["queue_wait_ms"] >= 15
    assert end["attempt_count"] == 2
    assert end["result_code"] == "AGENT_FEATURE_DISABLED"


def test_operation_and_error_text_cannot_be_injected_into_timing_log(monkeypatch, caplog):
    monkeypatch.setattr(mcp_telemetry.LOGGER, "propagate", True)

    def cards(operation: str) -> dict:
        return {"ok": False, "error": "crm_private_free_text", "warnings": ["private warning"]}

    result = mcp_telemetry.traced_tool(cards, "parts_store_cards")(operation="private operation")
    assert result["error"] == "crm_private_free_text"
    logs = [record.message for record in caplog.records if record.name == mcp_telemetry.LOGGER.name]
    assert logs and all("private" not in row for row in logs)
    end = json.loads(logs[-1])
    assert end["result_code"] == "other_error"
    assert end["operation_kind"] == "parts_store_cards"
    assert end["queue_wait_ms"] is None


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        ({"code": "source_urls_invalid_or_sensitive"}, "j1_validation"),
        ({"code": "automotive_context_invalid"}, "j1_validation"),
        ({"code": "j1_busy"}, "j1_limit"),
        ({"code": "source_limit_reached"}, "j1_limit"),
        ({"code": "j1_sources_executor_unavailable", "reason": "busy"}, "j1_limit"),
        ({"code": "j1_sources_executor_unavailable", "reason": "wait_timeout"}, "j1_unavailable"),
        ({"code": "j1_store_unavailable"}, "j1_unavailable"),
        ({"code": "job_not_found"}, "j1_no_data"),
        ({"code": "idempotency_conflict"}, "j1_conflict"),
        ({"code": "j1_busy private"}, "other_error"),
        ({"code": ["private"]}, "other_error"),
        ("private URL", "other_error"),
    ],
)
def test_j1_failure_records_only_a_known_class(monkeypatch, caplog, error, expected):
    monkeypatch.setattr(mcp_telemetry.LOGGER, "propagate", True)

    def fail(source_urls: list[str]) -> dict:
        return {"ok": False, "error": error, "job_id": "private", "message": source_urls[0]}

    result = mcp_telemetry.traced_tool(fail, "j1_research_sources")(["https://example.org/private"])
    assert result["error"] == error
    logs = [record.message for record in caplog.records if record.name == mcp_telemetry.LOGGER.name]
    assert logs and all("private" not in row and "example.org" not in row for row in logs)
    assert json.loads(logs[-1])["result_code"] == expected
