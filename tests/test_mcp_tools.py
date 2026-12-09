from __future__ import annotations

import asyncio
import json
import inspect
from pathlib import Path

import pytest
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError

from autostop_manager import config as manager_config
from autostop_manager.catalog_clients import PARTSAPI_METHOD_KEY_ENV_NAMES
import autostop_manager.mcp_tools as mcp_tools_module
from autostop_manager.mcp_server import build_server
from autostop_manager.mcp_tools import register_manager_tools
from autostop_manager.storage import StoreState
from autostop_manager.mcp_contract import mcp_schema_fingerprint as _mcp_schema_fingerprint


ROOT = Path(__file__).resolve().parents[1]
PARTSAPI_ENV_NAMES = ["PARTSAPI_KEY", "PARTSAPI_BASE_URL", *sorted(set(PARTSAPI_METHOD_KEY_ENV_NAMES.values()))]
STORE_RUNTIME_ENV_NAMES = [
    "AUTOSTOP_STORE_API_URL",
    "AUTOSTOP_STORE_READ_TOKEN",
    "AUTOSTOP_STORE_MANAGE_TOKEN",
    "AUTOSTOP_STORE_OWNER_TOKEN",
    "AUTOSTOP_STORE_QUOTE_TOKEN",
]


@pytest.fixture(autouse=True)
def _isolate_store_runtime_env(monkeypatch, tmp_path):
    monkeypatch.setenv("AUTOSTOP_MANAGER_ENV_FILE", str(tmp_path / "empty.env"))
    monkeypatch.setattr(manager_config, "_ENV_LOADED", False)
    for name in STORE_RUNTIME_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


def _clear_partsapi_env(monkeypatch):
    monkeypatch.setenv("AUTOSTOP_MANAGER_ENV_FILE", "/tmp/autostop-manager-test-empty.env")
    monkeypatch.setattr(manager_config, "_ENV_LOADED", False)
    for name in PARTSAPI_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


class _FakeServer:
    def __init__(self):
        self.tools = {}
        self.descriptions = {}
        self.options = {}

    def tool(self, name: str, description: str = "", **kwargs):
        def decorator(func):
            self.tools[name] = func
            self.descriptions[name] = description
            self.options[name] = kwargs
            return func

        return decorator


@pytest.mark.parametrize("revision", [True, False, "1", "null", "false", 1.5])
def test_native_automation_revision_rejects_original_invalid_types(tmp_path, monkeypatch, revision):
    calls = []

    class FakeAutomationClient:
        def __init__(self, **_kwargs):
            pass

        def request(self, *args, **kwargs):
            calls.append((args, kwargs))
            return {"ok": True, "data": {}}

    monkeypatch.setattr(mcp_tools_module, "AutomationControlClient", FakeAutomationClient)
    server = FastMCP("strict-revision-input")
    register_manager_tools(
        server, StoreState(tmp_path / "memory.sqlite3"), include_tools={"manager_automation_control"}
    )
    tool = server._tool_manager.get_tool("manager_automation_control")
    with pytest.raises(ToolError, match="expected_revision"):
        asyncio.run(tool.run({"operation": "preview", "expected_revision": revision}))
    assert calls == []


@pytest.mark.parametrize("revision", [None, 1])
def test_native_automation_preserves_valid_revision_and_encoded_payload(tmp_path, monkeypatch, revision):
    calls = []

    class FakeAutomationClient:
        def __init__(self, **_kwargs):
            pass

        def request(self, operation, payload, **kwargs):
            calls.append((operation, payload, kwargs))
            return {"ok": True, "data": {"operation": operation}}

    monkeypatch.setattr(mcp_tools_module, "AutomationControlClient", FakeAutomationClient)
    server = FastMCP("valid-revision-input")
    register_manager_tools(
        server, StoreState(tmp_path / "memory.sqlite3"), include_tools={"manager_automation_control"}
    )
    result = asyncio.run(
        server._tool_manager.get_tool("manager_automation_control").run(
            {"operation": "preview", "expected_revision": revision, "payload": '{"job_id":"synthetic"}'}
        )
    )
    assert result["ok"] is True
    assert calls == [("preview", {"job_id": "synthetic"}, {"idempotency_key": None, "expected_revision": revision})]


@pytest.mark.parametrize("field", ["model_year", "production_year", "transmission_speeds", "source_confidence"])
@pytest.mark.parametrize("value", ["null", "1", True])
def test_native_vehicle_identity_rejects_original_strict_scalars(tmp_path, monkeypatch, field, value):
    calls = []

    async def fake_decode(identifier, **kwargs):
        calls.append((identifier, kwargs))
        return {"ok": True}

    monkeypatch.setattr(mcp_tools_module, "decode_vehicle_identity_async", fake_decode)
    server = FastMCP("strict-identity-input")
    register_manager_tools(server, StoreState(tmp_path / "memory.sqlite3"), include_tools={"decode_vehicle_identity"})
    with pytest.raises(ToolError, match=field):
        asyncio.run(
            server._tool_manager.get_tool("decode_vehicle_identity").run({"identifier": "synthetic", field: value})
        )
    assert calls == []


def test_native_vehicle_identity_preserves_null_numbers_and_encoded_options(tmp_path, monkeypatch):
    calls = []

    async def fake_decode(identifier, **kwargs):
        calls.append((identifier, kwargs))
        return {"ok": True}

    monkeypatch.setattr(mcp_tools_module, "decode_vehicle_identity_async", fake_decode)
    server = FastMCP("valid-identity-input")
    register_manager_tools(server, StoreState(tmp_path / "memory.sqlite3"), include_tools={"decode_vehicle_identity"})
    result = asyncio.run(
        server._tool_manager.get_tool("decode_vehicle_identity").run(
            {
                "identifier": "synthetic",
                "model_year": None,
                "production_year": 2020,
                "transmission_speeds": 6,
                "source_confidence": 0.5,
                "options": '["synthetic"]',
                "live_vpic": False,
                "live_wmi": False,
            }
        )
    )
    assert result["ok"] is True
    context = calls[0][1]["crm_context"]
    assert context["model_year"] is None
    assert context["production_year"] == 2020
    assert context["transmission_speeds"] == 6
    assert context["source_confidence"] == 0.5
    assert context["options"] == ["synthetic"]


def test_decode_vehicle_identity_tool_forwards_live_wmi_toggle(tmp_path, monkeypatch):
    captured = {}

    async def fake_decode_vehicle_identity(identifier, **kwargs):
        captured["identifier"] = identifier
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(mcp_tools_module, "decode_vehicle_identity_async", fake_decode_vehicle_identity)
    server = _FakeServer()
    store = StoreState(tmp_path / "memory.sqlite3")

    register_manager_tools(server, store)
    result = asyncio.run(server.tools["decode_vehicle_identity"]("WBA00000000000000", live_vpic=False, live_wmi=False))

    assert result["ok"] is True
    assert captured["identifier"] == "WBA00000000000000"
    assert captured["live_vpic"] is False
    assert captured["live_wmi"] is False


@pytest.mark.parametrize("detail", ["summary", "full", None])
def test_decode_vehicle_identity_detail_preserves_safety_and_evidence(tmp_path, monkeypatch, detail):
    expected = {
        "ok": True,
        "status": "partial",
        "input_binding": {"identifier_kind": "vin", "identifier_sha256": "synthetic"},
        "vehicle_profile": {"make": "Volkswagen Group"},
        "field_statuses": {"make": {"status": "candidate"}},
        "provenance": {"make": [{"source_kind": "local_hint", "bound": False}]},
        "diagnostics": {"model_year": {"candidate_years": [1981, 2011]}},
        "missing_fields": ["engine", "model"],
        "conflicts": [{"field": "model", "code": "synthetic_conflict"}],
        "provider_errors": [{"code": "empty_result", "error_codes": ["7"]}],
        "processing": {"http_attempts": 0, "elapsed_ms": 1},
        "parts_lookup_readiness": {"exact_applicability_confirmed": False},
        "adapter_status": [{"source_id": "synthetic_provider"}],
        "lookup_plan": {"catalog_routes": [{"source_id": "synthetic_route"}]},
    }

    async def fake_decode(identifier, **kwargs):
        return expected

    monkeypatch.setattr(mcp_tools_module, "decode_vehicle_identity_async", fake_decode)
    server = _FakeServer()
    register_manager_tools(server, StoreState(tmp_path / "memory.sqlite3"))
    kwargs = {} if detail is None else {"detail": detail}
    response = asyncio.run(server.tools["decode_vehicle_identity"]("WVW00000000000000", **kwargs))
    for key in expected.keys() - {"adapter_status", "lookup_plan"}:
        assert response[key] == expected[key]
    if detail == "summary":
        assert "adapter_status" not in response and "lookup_plan" not in response
        assert response["presentation"] == {"detail": "summary", "omitted_fields": ["adapter_status", "lookup_plan"]}
    else:
        assert response["adapter_status"] == expected["adapter_status"]
        assert response["lookup_plan"] == expected["lookup_plan"]
        assert "presentation" not in response
    assert response["tool_execution"]["call_id"]
    assert "adapter_status" in expected and "lookup_plan" in expected


def test_decode_vehicle_identity_invalid_detail_never_calls_decoder(tmp_path, monkeypatch):
    async def forbidden_decode(*args, **kwargs):
        raise AssertionError("invalid detail must be rejected before decoder execution")

    monkeypatch.setattr(mcp_tools_module, "decode_vehicle_identity_async", forbidden_decode)
    server = _FakeServer()
    register_manager_tools(server, StoreState(tmp_path / "memory.sqlite3"))
    with pytest.raises(ValueError, match="detail must be summary or full"):
        asyncio.run(server.tools["decode_vehicle_identity"]("WVW00000000000000", detail="invalid"))


def test_vehicle_and_catalog_reads_have_read_only_annotations(tmp_path):
    server = _FakeServer()
    register_manager_tools(server, StoreState(tmp_path / "memory.sqlite3"))

    for name in (
        "decode_vehicle_identity",
        "decode_vehicle_identities",
        "partsapi_catalog_lookup",
        "resolve_vin_oem_parts",
        "lookup_original_parts",
        "verify_oem_candidates_web",
        "catalog_provider_status",
        "plan_oem_parts_providers",
    ):
        annotations = server.options[name]["annotations"]
        assert annotations.readOnlyHint is True
        assert annotations.destructiveHint is False


def test_native_e8_tools_forward_public_research_without_writes(tmp_path, monkeypatch):
    calls = []

    def record(name):
        def invoke(**kwargs):
            calls.append((name, kwargs))
            return {"ok": True, "capability": name}

        return invoke

    names = ("search_web_multi", "fetch_page_excerpt", "fetch_page_browser")
    for name in names:
        monkeypatch.setattr(mcp_tools_module, name, record(name))
    server = _FakeServer()
    register_manager_tools(
        server,
        StoreState(tmp_path / "memory.sqlite3"),
        include_tools=set(names),
    )

    assert set(server.tools) == set(names)
    assert server.tools["search_web_multi"]("pads price", limit=4)["ok"] is True
    assert server.tools["fetch_page_excerpt"]("https://example.com/part")["ok"] is True
    assert server.tools["fetch_page_browser"]("https://example.com/part", wait_ms=0)["ok"] is True
    assert [name for name, _ in calls] == list(names)
    for name in names:
        annotations = server.options[name]["annotations"]
        assert annotations.readOnlyHint is True
        assert annotations.destructiveHint is False
        assert annotations.openWorldHint is True


def test_native_j1_sources_reuses_job_and_accepts_follow_up(tmp_path, monkeypatch):
    monkeypatch.setenv("AUTOSTOP_J1_CACHE_DIR", str(tmp_path / "public"))
    server = FastMCP("supplied-public-sources")
    register_manager_tools(server, StoreState(tmp_path / "state.sqlite3"), include_tools={"j1_research_sources"})
    tool = server._tool_manager.get_tool("j1_research_sources")
    assert tool.is_async
    create = {
        "objective": "Compare two seat heater variants",
        "source_urls": ["https://example.org/catalog/heated-seat"],
        "idempotency_key": "synthetic-batch-1",
    }

    async def run():
        invalid = await tool.run({**create, "job_id": "null"})
        assert invalid["error"]["code"] == "job_id_invalid"
        with pytest.raises(ToolError):
            await tool.run({**create, "source_urls": json.dumps(create["source_urls"])})
        assert not (tmp_path / "public").exists()
        first = await tool.run(create)
        assert first["ok"] and first["added"] == 1
        replay = await tool.run(create)
        assert replay["job_id"] == first["job_id"] and replay["added"] == 0
        extended = await tool.run({"job_id": first["job_id"], "source_urls": ["https://example.org/options"]})
        assert extended["ok"] and extended["sources_total"] == 2

    asyncio.run(run())


def test_native_j1_tools_forward_job_operations(tmp_path, monkeypatch):
    names = (
        "j1_research_start",
        "j1_research_status",
        "j1_research_results",
        "j1_research_document",
        "j1_research_report",
        "j1_research_add_queries",
        "j1_research_cancel",
    )
    implementations = (
        "start_research",
        "research_status",
        "research_results",
        "research_document",
        "research_report",
        "research_add_queries",
        "research_cancel",
    )
    calls = []

    for name in implementations:

        def record(*, _name=name, **kwargs):
            calls.append((_name, kwargs))
            return {"ok": True}

        monkeypatch.setattr(mcp_tools_module, name, record)

    server = _FakeServer()
    register_manager_tools(server, StoreState(tmp_path / "memory.sqlite3"), include_tools=set(names))

    assert set(server.tools) == set(names)
    assert server.tools["j1_research_start"]("public question", ["русский", "english"], 40)["ok"]
    assert server.tools["j1_research_status"]("job-1")["ok"]
    assert server.tools["j1_research_results"]("job-1", "term", 2, 5)["ok"]
    assert server.tools["j1_research_document"]("job-1", "doc-1", 100, 500)["ok"]
    assert server.tools["j1_research_report"]("job-1")["ok"]
    assert server.tools["j1_research_add_queries"]("job-1", ["another"])["ok"]
    assert server.tools["j1_research_cancel"]("job-1")["ok"]
    assert [name for name, _ in calls] == list(implementations)
    assert calls[0][1] == {
        "objective": "public question",
        "queries": ["русский", "english"],
        "max_pages": 40,
        "automotive_context": None,
        "profile": "general",
    }
    assert calls[3][1] == {
        "job_id": "job-1",
        "document_id": "doc-1",
        "offset": 100,
        "max_chars": 500,
        "page": None,
        "ocr": False,
    }
    assert calls[4][1] == {"job_id": "job-1"}


def test_benchmark_vin_parts_lookup_tool_is_registered(tmp_path, monkeypatch):
    _clear_partsapi_env(monkeypatch)
    monkeypatch.delenv("VIN17_ACCOUNT", raising=False)
    monkeypatch.delenv("VIN17_SECRET", raising=False)
    server = _FakeServer()
    store = StoreState(tmp_path / "memory.sqlite3")

    register_manager_tools(server, store)

    assert "benchmark_vin_parts_lookup" in server.tools
    result = server.tools["benchmark_vin_parts_lookup"](
        [{"identifier": "MR41S123456", "make": "Suzuki", "model": "Hustler", "model_year": 2018}],
        requested_part="передние колодки",
        live_vpic=False,
    )
    rendered = json.dumps(result, ensure_ascii=False)

    assert result["summary"]["count"] == 1
    assert result["summary"]["part_intent_recognized_count"] == 1
    assert "PARTSAPI_VINDECODE_KEY" in result["summary"]["missing_env_names"]
    assert "PARTSAPI_KEY" not in result["summary"]["missing_env_names"]
    assert "MR41S123456" not in rendered
    assert "MR41S-123456" not in rendered


def test_benchmark_vin_parts_lookup_tool_forwards_timeout(tmp_path, monkeypatch):
    captured = {}

    def fake_benchmark_vin_parts_lookup(items, **kwargs):
        captured["items"] = items
        captured.update(kwargs)
        return {"ok": True}

    monkeypatch.setattr(mcp_tools_module, "benchmark_vin_parts_lookup", fake_benchmark_vin_parts_lookup)
    server = _FakeServer()
    store = StoreState(tmp_path / "memory.sqlite3")

    register_manager_tools(server, store)
    result = server.tools["benchmark_vin_parts_lookup"](
        [{"identifier": "MR41S123456"}],
        requested_part="передние колодки",
        partsapi_timeout=7.5,
    )

    assert result["ok"] is True
    assert captured["partsapi_timeout"] == 7.5


def test_lookup_public_automotive_evidence_tool_is_registered(tmp_path, monkeypatch):
    server = _FakeServer()
    store = StoreState(tmp_path / "memory.sqlite3")
    monkeypatch.setattr(
        mcp_tools_module,
        "lookup_public_automotive_evidence",
        lambda **kwargs: {"ok": True, "input_context": kwargs, "evidence": []},
    )

    register_manager_tools(server, store)

    assert "lookup_public_automotive_evidence" in server.tools
    result = server.tools["lookup_public_automotive_evidence"](
        make="Mercedes-Benz",
        model="C-Class",
        model_year=2020,
        topics=["recalls"],
    )
    assert result["ok"] is True
    assert result["input_context"]["make"] == "Mercedes-Benz"
    assert result["input_context"]["topics"] == ["recalls"]


def test_verify_oem_candidates_web_tool_is_registered_and_read_only(tmp_path, monkeypatch):
    server = _FakeServer()
    store = StoreState(tmp_path / "memory.sqlite3")
    captured = {}
    monkeypatch.setattr(
        mcp_tools_module,
        "verify_oem_candidates_web",
        lambda **kwargs: captured.update(kwargs) or {"ok": True, "status": "prepared_no_network"},
    )

    register_manager_tools(server, store)
    result = server.tools["verify_oem_candidates_web"](
        candidates=[{"part_number": "4H0 615 301", "brand": "AUDI"}],
        make="Audi",
        model_year=2016,
        engine="3.0 TDI",
        axle="front",
        side="left",
        position="inner",
    )

    assert result["ok"] is True
    assert captured["candidates"][0]["part_number"] == "4H0 615 301"
    assert captured["axle"] == "front"
    assert captured["side"] == "left"
    assert captured["position"] == "inner"
    annotations = server.options["verify_oem_candidates_web"]["annotations"]
    assert annotations.readOnlyHint is True
    assert annotations.destructiveHint is False


def test_assess_part_market_tool_is_registered_and_read_only(tmp_path, monkeypatch):
    server = _FakeServer()
    captured = {}
    monkeypatch.setattr(
        mcp_tools_module,
        "assess_part_market",
        lambda **kwargs: captured.update(kwargs) or {"ok": True, "schema": "PartMarketAssessmentV1"},
    )

    register_manager_tools(server, StoreState(tmp_path / "memory.sqlite3"), include_tools={"assess_part_market"})
    result = server.tools["assess_part_market"](
        article="1712024",
        brand="Ford",
        observations=[{"source": "synthetic"}],
        target_region="Красноярск",
    )

    assert result["ok"] is True
    assert captured["article"] == "1712024"
    assert captured["brand"] == "Ford"
    assert captured["target_region"] == "Красноярск"
    annotations = server.options["assess_part_market"]["annotations"]
    assert annotations.readOnlyHint is True
    assert annotations.destructiveHint is False


def test_selective_registration_keeps_only_requested_tools(tmp_path):
    server = _FakeServer()

    register_manager_tools(
        server,
        StoreState(tmp_path / "memory.sqlite3"),
        include_tools={
            "store_owner_api",
            "store_owner_capabilities",
            "store_runtime_status",
        },
    )

    assert set(server.tools) == {
        "store_owner_api",
        "store_owner_capabilities",
        "store_runtime_status",
    }


def test_manager_mcp_catalog_matches_registered_tools(tmp_path):
    server = _FakeServer()
    store = StoreState(tmp_path / "memory.sqlite3")

    register_manager_tools(server, store)

    catalog = json.loads((ROOT / "docs/agent/manager_mcp_catalog.json").read_text(encoding="utf-8"))
    assert catalog["expected_tool_count"] == len(catalog["expected_tool_names"]) == len(server.tools)
    assert set(catalog["expected_tool_names"]) == set(server.tools)


def test_manager_mcp_catalog_fingerprint_matches_live_input_schemas():
    server = build_server()
    schemas = {name: tool.parameters for name, tool in server._tool_manager._tools.items()}
    catalog = json.loads((ROOT / "docs/agent/manager_mcp_catalog.json").read_text(encoding="utf-8"))

    assert len(schemas) == catalog["expected_tool_count"]
    assert catalog["schema_fingerprint"] == _mcp_schema_fingerprint(schemas)


def test_effectful_manager_tools_advertise_their_actual_effects(tmp_path):
    server = _FakeServer()
    register_manager_tools(server, StoreState(tmp_path / "memory.sqlite3"))

    expected = {
        "j1_research_sources": (False, False, True),
        "j1_research_start": (False, False, True),
        "j1_research_document": (True, False, False),
        "j1_research_vin": (True, False, True),
        "j1_research_record_facts": (True, False, False),
        "j1_research_add_queries": (True, False, True),
        "j1_research_status": (True, False, False),
        "j1_research_results": (True, False, False),
        "j1_research_report": (True, False, False),
        "j1_research_cancel": (True, False, False),
        "manager_automation_control": (True, False, False),
        "store_digest": (False, False, False),
        "store_management_action": (True, True, False),
        "store_quote_conductor": (True, False, False),
    }
    for name, (destructive, idempotent, open_world) in expected.items():
        annotations = server.options[name]["annotations"]
        assert annotations.readOnlyHint is False, name
        assert annotations.destructiveHint is destructive, name
        assert annotations.idempotentHint is idempotent, name
        assert annotations.openWorldHint is open_world, name


def test_partsapi_description_advertises_only_accepted_operations():
    from autostop_manager.catalog_clients import PARTSAPI_OPERATIONS

    server = build_server()
    description = server._tool_manager._tools["partsapi_catalog_lookup"].description
    advertised = description.split("Valid operation values: ", 1)[1].split(".", 1)[0]
    assert set(advertised.split(", ")) == set(PARTSAPI_OPERATIONS)


def test_internal_store_adapter_tools_are_registered_with_stable_schemas(tmp_path):
    server = _FakeServer()
    store = StoreState(tmp_path / "memory.sqlite3")
    register_manager_tools(server, store)

    expected_parameters = {
        "store_runtime_status": ["live", "bootstrap_snapshot"],
        "store_digest": ["baseline", "since", "cursor", "ack_token", "limit", "stream", "summary_mode"],
        "store_search": ["entity", "query", "filters", "cursor", "limit"],
        "store_entity_context": ["entity", "entity_id", "detail"],
        "download_store_quote_vin_photo": ["quote_request_id", "expected_photo_sha256"],
        "store_management_action": [
            "domain",
            "action",
            "target_id",
            "planned_changes",
            "owner_intent",
            "expected_updated_at",
            "idempotency_key",
            "correlation_id",
            "mode",
        ],
        "store_quote_conductor": [
            "operation",
            "quote_request_id",
            "run_id",
            "expected_state_version",
            "expected_revision",
            "idempotency_key",
            "correlation_id",
            "entries",
            "coverage",
            "customer_response",
            "evidence",
            "consent_context_hash",
            "published_snapshot_hash",
            "mode",
        ],
    }

    for tool, parameters in expected_parameters.items():
        assert tool in server.tools
        assert list(inspect.signature(server.tools[tool]).parameters) == parameters
        assert "INTERNAL_ONLY" in server.descriptions[tool]

    status = server.tools["store_runtime_status"]()
    assert status["format"] == "store_agent_v1"
    assert status["status"] == "degraded"


def test_store_analytics_tool_is_registered_as_read_only_raw_and_uses_internal_runtime_config(
    tmp_path,
    monkeypatch,
):
    server = _FakeServer()
    store = StoreState(tmp_path / "memory.sqlite3")
    captured = {}

    monkeypatch.setattr(
        mcp_tools_module,
        "get_store_api_url",
        lambda: "http://autostop-app:8000/internal/agent/v1",
    )
    monkeypatch.setattr(mcp_tools_module, "get_store_read_token", lambda: "runtime-secret")

    def fake_report(**kwargs):
        captured.update(kwargs)
        return {"ok": True, "format": "store_analytics_report_v1"}

    monkeypatch.setattr(mcp_tools_module, "get_store_analytics_report", fake_report)
    register_manager_tools(server, store)

    result = server.tools["get_store_analytics_report"](
        query="сколько посетителей сегодня",
        period="auto",
        top_limit=5,
    )

    assert result["ok"] is True
    assert "READ_ONLY RAW_CAPABILITY" in server.descriptions["get_store_analytics_report"]
    assert captured == {
        "api_url": "http://autostop-app:8000/internal/agent/v1",
        "read_token": "runtime-secret",
        "query": "сколько посетителей сегодня",
        "period": "auto",
        "date_from": None,
        "date_to": None,
        "top_limit": 5,
    }


def test_store_owner_tools_are_guarded_and_forward_schema_bound_contract(tmp_path, monkeypatch):
    server = _FakeServer()
    store = StoreState(tmp_path / "memory.sqlite3")
    captured = {}

    class FakeOwnerClient:
        def __init__(self, **kwargs):
            captured["config"] = kwargs

        def list_capabilities(self, **kwargs):
            captured["list"] = kwargs
            return {"ok": True, "format": "autostop_store_owner_api_v1", "items": []}

        def prepare_invocation(self, operation_id, **kwargs):
            if operation_id == "get_part":
                method, risk = "GET", "read"
            else:
                method, risk = "PATCH", "write"
            return {
                "ok": True,
                "summary": {
                    "operation_id": operation_id,
                    "method": method,
                    "path": "/api/v1/parts/{id}",
                    "concrete_path": f"/api/v1/parts/{kwargs['path_parameters']['id']}",
                    "risk": risk,
                    "schema_hash": "a" * 64,
                    "path_parameters": ["id"],
                    "query_fields": [],
                    "query_sha256": "b" * 64,
                    "request_sha256": "c" * 64,
                    "plan_hash": "d" * 64,
                    "verification_class": "exact_entity" if method != "GET" else "operation_specific_state",
                    "revision_required": method != "GET",
                },
            }

        def invoke(self, **kwargs):
            captured.setdefault("invoke", []).append(kwargs)
            return {
                "ok": True,
                "format": "autostop_store_owner_api_v1",
                "status": "completed" if kwargs["mode"] == "read" else "compensating",
                "meta": {"readback_required": kwargs["mode"] != "read"},
            }

    monkeypatch.setattr(mcp_tools_module, "StoreOwnerApiClient", FakeOwnerClient)
    monkeypatch.setattr(
        mcp_tools_module,
        "get_store_api_url",
        lambda: "http://autostop-app:8000/internal/agent/v1",
    )
    monkeypatch.setattr(mcp_tools_module, "get_store_owner_token", lambda: "owner-runtime-secret")
    register_manager_tools(server, store)

    assert "READ_ONLY RAW_CAPABILITY" in server.descriptions["store_owner_capabilities"]
    assert "OWNER_SCOPED RAW_CAPABILITY" in server.descriptions["store_owner_api"]
    assert "dry-run proof" in server.descriptions["store_owner_api"]
    assert captured["config"] == {
        "agent_api_url": "http://autostop-app:8000/internal/agent/v1",
        "owner_token": "owner-runtime-secret",
    }
    assert (
        server.tools["store_owner_capabilities"](
            query="parts",
            limit=10,
            operation_id="update_part",
        )["ok"]
        is True
    )
    assert captured["list"] == {
        "query": "parts",
        "limit": 10,
        "operation_id": "update_part",
    }

    read = server.tools["store_owner_api"](
        operation_id="get_part",
        mode="read",
        path_parameters={"id": "part-1"},
    )
    assert read["status"] == "completed"
    assert read["meta"]["contract_id"] is None

    mismatch = server.tools["store_owner_api"](
        operation_id="update_part",
        mode="dry_run",
        target_id="part-other",
        path_parameters={"id": "part-1"},
        body={"name": "Updated"},
        owner_intent="Обновить точную карточку товара",
        idempotency_key="store-owner-update-mismatch-001",
        expected_revision="2026-07-21T00:00:00Z",
    )
    assert mismatch["error"]["code"] == "store_owner_target_binding_mismatch"

    missing_correlation = server.tools["store_owner_api"](
        operation_id="update_part",
        mode="dry_run",
        target_id="part-1",
        path_parameters={"id": "part-1"},
        body={"name": "Updated"},
        owner_intent="Обновить точную карточку товара",
        idempotency_key="store-owner-update-derived-001",
        expected_revision="2026-07-21T00:00:00Z",
    )
    assert missing_correlation["error"]["code"] == "store_owner_correlation_id_required"

    dry_prepare = server.tools["store_owner_api"](
        operation_id="update_part",
        mode="prepare",
        target_id="part-1",
        path_parameters={"id": "part-1"},
        body={"name": "Updated"},
        owner_intent="Обновить точную карточку товара",
        idempotency_key="store-owner-update-planned-001",
        correlation_id="store-owner-update-flow-001",
        expected_revision="2026-07-21T00:00:00Z",
    )
    assert dry_prepare["status"] == "validated"
    assert dry_prepare["summary"]["prepared_for_mode"] == "dry_run"
    assert dry_prepare["meta"]["request_dispatched"] is False
    dry_contract_id = dry_prepare["meta"]["contract_id"]
    contract_mismatch = server.tools["store_owner_api"](
        operation_id="update_part",
        mode="dry_run",
        target_id="part-1",
        path_parameters={"id": "part-1"},
        body={"name": "Updated"},
        owner_intent="Обновить точную карточку товара",
        idempotency_key="store-owner-update-planned-001",
        correlation_id="store-owner-update-flow-001",
        expected_revision="2026-07-21T00:00:00Z",
        expected_contract_id="ac_" + "0" * 20,
    )
    assert contract_mismatch["error"]["code"] == "store_owner_action_contract_mismatch"

    planned = server.tools["store_owner_api"](
        operation_id="update_part",
        mode="dry_run",
        target_id="part-1",
        path_parameters={"id": "part-1"},
        body={"name": "Updated"},
        owner_intent="Обновить точную карточку товара",
        idempotency_key="store-owner-update-planned-001",
        correlation_id="store-owner-update-flow-001",
        expected_revision="2026-07-21T00:00:00Z",
        expected_contract_id=dry_contract_id,
    )
    assert planned["status"] == "compensating"
    assert captured["invoke"][-1]["correlation_id"] == "store-owner-update-flow-001"

    apply_prepare = server.tools["store_owner_api"](
        operation_id="update_part",
        mode="prepare",
        target_id="part-1",
        path_parameters={"id": "part-1"},
        body={"name": "Updated"},
        owner_intent="Обновить точную карточку товара",
        idempotency_key="store-owner-update-part-001",
        correlation_id="store-owner-update-part-001",
        expected_revision="2026-07-21T00:00:00Z",
        prepare_for_mode="apply",
    )
    assert apply_prepare["summary"]["prepared_for_mode"] == "apply"
    apply_contract_id = apply_prepare["meta"]["contract_id"]
    write = server.tools["store_owner_api"](
        operation_id="update_part",
        mode="apply",
        target_id="part-1",
        path_parameters={"id": "part-1"},
        body={"name": "Updated"},
        owner_intent="Обновить точную карточку товара",
        idempotency_key="store-owner-update-part-001",
        correlation_id="store-owner-update-part-001",
        expected_revision="2026-07-21T00:00:00Z",
        expected_contract_id=apply_contract_id,
        dry_run_proof="b" * 64,
    )

    assert write["status"] == "compensating"
    assert write["meta"]["contract_id"]
    assert write["meta"]["operation_id"] == "update_part"
    assert len(write["meta"]["target_ref_sha256"]) == 64
    assert len(write["meta"]["expected_revision_sha256"]) == 64
    assert write["meta"]["request_sha256"] == "c" * 64
    assert write["meta"]["schema_hash"] == "a" * 64
    assert captured["invoke"][-1]["dry_run_proof"] == "b" * 64


def test_crm_mcp_catalog_counts_are_current():
    catalog = json.loads((ROOT / "docs/agent/crm_mcp_catalog.json").read_text(encoding="utf-8"))

    assert catalog["format"] == "mcp_surface_manifest_v1"
    assert catalog["expected_tool_count"] == len(catalog["expected_tool_names"]) == 24
    assert "agent_bootstrap" in catalog["expected_tool_names"]
    assert "call_raw_capability" in catalog["expected_tool_names"]
    assert "agent_document_workflow" in catalog["expected_tool_names"]
    assert "agent_finance_workflow" in catalog["expected_tool_names"]
    assert "prepare_action_contract" in catalog["expected_tool_names"]
    assert "prepare_crm_card_action" not in catalog["expected_tool_names"]


def test_native_automation_tools_forward_safe_control_contracts(tmp_path, monkeypatch):
    calls: list[dict[str, object]] = []

    class FakeAutomationClient:
        def __init__(self, *, actor):
            assert actor == {"kind": "codex", "id": "manager-mcp", "is_admin": True}

        def request(
            self,
            operation,
            payload=None,
            *,
            idempotency_key=None,
            expected_revision=None,
        ):
            calls.append(
                {
                    "operation": operation,
                    "payload": payload,
                    "idempotency_key": idempotency_key,
                    "expected_revision": expected_revision,
                }
            )
            if operation == "readiness":
                raise OSError("controller unavailable")
            if operation == "archive":
                return {
                    "ok": False,
                    "error": {
                        "code": "automation_revision_conflict",
                        "job_id": "job-1",
                        "revision": 8,
                        "expected_revision": 7,
                        "current_revision": 8,
                        "unsafe_detail": {"must_not": "escape"},
                    },
                }
            if operation == "run_now":
                return {"ok": False, "error": "malformed"}
            return {"ok": True, "data": {"operation": operation, "payload": payload}}

    monkeypatch.setattr(mcp_tools_module, "AutomationControlClient", FakeAutomationClient)
    server = _FakeServer()
    register_manager_tools(
        server,
        StoreState(tmp_path / "memory.sqlite3"),
        include_tools={"manager_automations", "manager_automation_control"},
    )

    assert set(server.tools) == {"manager_automations", "manager_automation_control"}
    read_annotations = server.options["manager_automations"]["annotations"]
    assert read_annotations.readOnlyHint is False
    assert read_annotations.destructiveHint is False
    assert read_annotations.idempotentHint is False
    assert read_annotations.openWorldHint is False
    control_annotations = server.options["manager_automation_control"]["annotations"]
    assert control_annotations.readOnlyHint is False
    assert control_annotations.destructiveHint is True
    assert control_annotations.idempotentHint is False
    assert control_annotations.openWorldHint is False

    def assert_response(result, expected, tool_name):
        assert {key: value for key, value in result.items() if key != "tool_execution"} == expected
        trace = result["tool_execution"]
        assert trace["tool"] == tool_name and trace["call_id"]
        assert trace["wall_ms"] >= 0 and trace["started_at"] <= trace["ended_at"]
        assert trace["outcome"] == ("ok" if expected["ok"] else "error")
        assert "unsafe_detail" not in json.dumps(trace)

    status = server.tools["manager_automations"](operation="status", job_id="job-1", include_archived=True)
    assert_response(
        status,
        {"ok": True, "operation": "status", "payload": {"job_id": "job-1", "include_archived": True}},
        "manager_automations",
    )
    templates = server.tools["manager_automations"](operation="templates")
    assert templates["payload"] == {}
    assert_response(
        server.tools["manager_automations"](operation="readiness"),
        {"ok": False, "error": "automation_control_unavailable"},
        "manager_automations",
    )

    created = server.tools["manager_automation_control"](
        operation="create_from_template",
        payload={"template_id": "crm_digest_v1"},
        idempotency_key="create-digest-0001",
    )
    assert created["ok"] is True
    conflict = server.tools["manager_automation_control"](
        operation="archive",
        payload={"job_id": "job-1"},
        idempotency_key="archive-job-0001",
        expected_revision=7,
    )
    assert_response(
        conflict,
        {
            "ok": False,
            "error": "automation_revision_conflict",
            "job_id": "job-1",
            "revision": 8,
            "expected_revision": 7,
            "current_revision": 8,
        },
        "manager_automation_control",
    )
    assert_response(
        server.tools["manager_automation_control"](operation="run_now", payload={"job_id": "job-1"}),
        {"ok": False, "error": "automation_control_failed"},
        "manager_automation_control",
    )
    assert calls[-2]["expected_revision"] == 7
    assert calls[-2]["idempotency_key"] == "archive-job-0001"
